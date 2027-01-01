import json
import os
from logging import getLogger
from typing import Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from pydantic import HttpUrl
from pydantic.type_adapter import TypeAdapter

from app.models.ogp_models import OGP
from app.settings.bluesky_settings import BLUESKY_REQUEST_TIMEOUT

log_level = os.getenv("LOG_LEVEL", "INFO")
logger = getLogger("uvicorn.app")
logger.setLevel(log_level)

MAX_OGP_REDIRECTS = 10


def _resolve_redirects(
    url: str, headers: dict, cookies: Optional[dict] = None
) -> Optional[requests.Response]:
    """3xxのリダイレクトを自前で辿り、最終的なレスポンスを返す。
    requestsのデフォルトのリダイレクト追跡では、Locationヘッダーの無い3xxで
    追跡が止まってしまうサイトがあるため、明示的に辿る。
    Locationヘッダーが無い3xx、同一URLへの回帰、規定回数を超えるリダイレクトなど、
    本当に解決不能な場合のみNoneを返す。
    """
    visited: set[str] = set()
    current_url = url
    for _ in range(MAX_OGP_REDIRECTS):
        response = requests.get(
            current_url,
            headers=headers,
            cookies=cookies,
            timeout=BLUESKY_REQUEST_TIMEOUT,
            allow_redirects=False,
        )
        if 300 <= response.status_code < 400:
            location = response.headers.get("Location")
            if not location:
                logger.warning(
                    "OGP redirect missing Location header: status=%s url=%s",
                    response.status_code,
                    current_url,
                )
                return None
            next_url = urljoin(current_url, location)
            if next_url in visited:
                logger.warning(
                    "OGP redirect loop detected: from=%s to=%s",
                    current_url,
                    next_url,
                )
                return None
            logger.info(
                "OGP redirecting: status=%s from=%s to=%s",
                response.status_code,
                current_url,
                next_url,
            )
            visited.add(next_url)
            current_url = next_url
            continue
        return response
    logger.warning(
        "OGP exceeded max redirects (%s): start_url=%s last_url=%s",
        MAX_OGP_REDIRECTS,
        url,
        current_url,
    )
    return None


def _get_ogp_from_requests(
    url: str, user_agent: str, cookies: Optional[dict] = None
) -> Optional[OGP]:
    """Retrieve OGP using requests"""
    headers = {"User-Agent": user_agent}
    logger.info("OGP fetch via requests started: url=%s", url)
    try:
        response = _resolve_redirects(url, headers, cookies)

        if response is None:
            logger.warning("OGP fetch via requests failed to resolve response: url=%s", url)
            return None
        if response.status_code != 200:
            logger.warning(
                "OGP fetch via requests returned non-200 status: status=%s url=%s",
                response.status_code,
                url,
            )
            return None

        soup = BeautifulSoup(response.text, "html.parser")

        og_title = soup.find("meta", attrs={"property": "og:title"})
        og_description = soup.find("meta", attrs={"name": "description"})
        og_image = soup.find("meta", attrs={"property": "og:image"})
        og_url = soup.find("meta", attrs={"property": "og:url"})
        og_site_name = soup.find("meta", attrs={"property": "og:site_name"})
        og_type = soup.find("meta", attrs={"property": "og:type"})

        if og_title or og_description or og_image or og_url or og_site_name or og_type:
            ogp = OGP(
                title=og_title.get("content") if og_title else None,  # type: ignore
                description=og_description.get("content") if og_description else None,  # type: ignore
                image=og_image.get("content") if og_image else None,  # type: ignore
                url=og_url.get("content") if og_url else None,  # type: ignore
                site_name=og_site_name.get("content") if og_site_name else None,  # type: ignore
                type=og_type.get("content") if og_type else None,  # type: ignore
            )
            logger.info("OGP fetch via requests succeeded: url=%s", url)
            return ogp
        else:
            logger.warning("OGP meta tags not found in response: url=%s", url)
            return None
    except Exception as e:
        logger.error("OGP fetch via requests error: url=%s error=%s", url, e)
        return None


def _get_ogp_from_bluesky(url: str, user_agent: str) -> Optional[OGP]:
    """Retrieve OGP using cardyb.bsky.app"""
    headers = {"User-Agent": user_agent}
    request_url = f"https://cardyb.bsky.app/v1/extract?url={url}"
    logger.info("OGP fetch via cardyb started: url=%s", url)
    try:
        response = requests.get(
            request_url, headers=headers, timeout=BLUESKY_REQUEST_TIMEOUT
        )
        if response.status_code != 200:
            logger.warning(
                "OGP fetch via cardyb returned non-200 status: status=%s url=%s",
                response.status_code,
                url,
            )
            return None

        response_obj = json.loads(response.text)
        if response_obj["error"]:
            logger.warning(
                "OGP fetch via cardyb returned error: url=%s error=%s",
                url,
                response_obj["error"],
            )
            return None

        logger.info("OGP fetch via cardyb succeeded: url=%s", url)
        return OGP(
            title=response_obj["title"],
            description=response_obj["description"],
            image=response_obj["image"] if response_obj["image"] else None,
            url=response_obj["url"] if response_obj["url"] else None,
        )
    except Exception as e:
        logger.error("OGP fetch via cardyb error: url=%s error=%s", url, e)
        return None


def _get_ogp_from_amazon(url: str, user_agent: str) -> Optional[OGP]:
    """Retrieve OGP from Amazon and if it's not available return mock ogp data"""
    ogp = _get_ogp_from_bluesky(url, user_agent)
    if ogp is None:
        return None

    if not ogp.title or not ogp.description:
        try:
            res = requests.get(url, headers={"User-Agent": user_agent})
            if res.status_code != 200:
                logger.warning(
                    "OGP Amazon fallback returned non-200 status: status=%s url=%s",
                    res.status_code,
                    url,
                )
                return None
            soup = BeautifulSoup(res.text, "html.parser")
            title = soup.find("head").find("title").text

            return OGP(
                title=title,
                description=title,
                url=TypeAdapter(HttpUrl).validate_python(url),
            )
        except Exception as e:
            logger.error("OGP Amazon fallback error: url=%s error=%s", url, e)
            return None

    if ogp:
        return ogp

    return None


def get_ogp(url: str) -> Optional[OGP]:
    """Get OGP data from the specified URL."""

    # if x.com or twitter.com -> use requests
    if url.find("x.com") != -1 or url.find("twitter.com") != -1:
        user_agent = "facebookexternalhit/1.1"
        logger.info("Fetching OGP with requests (x/twitter): url=%s", url)
        return _get_ogp_from_requests(url, user_agent)
    if url.find("amazon.co.jp") != -1:
        user_agent = "Mozilla/5.0 (Windows NT 6.1; Win64; x64)"
        logger.info("Fetching OGP with cardyb (amazon.co.jp): url=%s", url)
        return _get_ogp_from_bluesky(url, user_agent)
    if url.find("amzn.to") != -1:
        user_agent = "Mozilla/5.0 (Windows NT 6.1; Win64; x64)"
        logger.info("Fetching OGP with cardyb (amzn.to): url=%s", url)
        return _get_ogp_from_bluesky(url, user_agent)
    # DMM/FANZAはcardyb.bsky.appでは取得できないため直接取得する。
    # 年齢確認ページにリダイレクトされないようCookieを付与する
    if (
        url.find("dmm.co.jp") != -1
        or url.find("dmm.com") != -1
        or url.find("fanza.com") != -1
        or url.find("fanza.co.jp") != -1
    ):
        user_agent = "Mozilla/5.0 (Windows NT 6.1; Win64; x64)"
        logger.info("Fetching OGP with requests (dmm/fanza): url=%s", url)
        return _get_ogp_from_requests(
            url, user_agent, cookies={"age_check_done": "1"}
        )
    # 楽天はcardyb.bsky.appでは取得できないため直接取得する
    if url.find("rakuten.co.jp") != -1 or url.find("r10.to") != -1:
        user_agent = "Mozilla/5.0 (Windows NT 6.1; Win64; x64)"
        logger.info("Fetching OGP with requests (rakuten): url=%s", url)
        return _get_ogp_from_requests(url, user_agent)
    # elif url.find("amazon.co.jp") != -1:
    #    user_agent = "facebookexternalhit"
    #    return _get_ogp_from_requests(url, user_agent)
    else:
        user_agent = "Mozilla/5.0 (Windows NT 6.1; Win64; x64)"
        logger.info("Fetching OGP with cardyb (default): url=%s", url)
        return _get_ogp_from_bluesky(url, user_agent)

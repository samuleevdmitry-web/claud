"""YouTube: публичные данные канала через YouTube Data API v3 по ключу API (Google Cloud → «Учётные данные»).

channels.list — подписчики (YouTube округляет их до трёх значащих цифр), всего просмотров и видео, плейлист загрузок;
playlistItems.list — видео канала, новые первыми; videos.list — просмотры, лайки и комментарии каждого видео.
Квота ключа — 10 000 единиц в день; ежедневный сбор тратит десятки.
"""

from __future__ import annotations

import re
from datetime import date, datetime

import requests

from analytics.sources.social import Account, Post, SocialError

API = "https://www.googleapis.com/youtube/v3/"
MAX_VIDEOS = 500


def channel_ref(value: str) -> dict:
    """«https://youtube.com/@osoldos6388», «@osoldos6388», «UC…» → параметр поиска канала."""
    v = value.strip().rstrip("/")
    v = re.sub(r"^(https?://)?(www\.|m\.)?youtube\.com/", "", v)
    if v.startswith("channel/"):
        v = v.split("/", 1)[1]
    if re.fullmatch(r"UC[\w-]{22}", v):
        return {"id": v}
    return {"forHandle": "@" + v.lstrip("@").split("/")[0]}


def _seconds(iso: str | None) -> int | None:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    if not m:
        return None
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + s


class YoutubeClient:
    def __init__(self, key: str, session: requests.Session | None = None):
        if not key:
            raise SocialError("Не задан YOUTUBE_API_KEY — ключ YouTube Data API")
        self.key, self.session = key, session or requests.Session()

    def _get(self, method: str, **params) -> dict:
        try:
            resp = self.session.get(API + method, params={**params, "key": self.key}, timeout=60)
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            raise SocialError(f"YouTube не ответил ({type(exc).__name__})") from exc
        if resp.status_code >= 400 or "error" in data:
            err = data.get("error") or {}
            reasons = {e.get("reason") for e in err.get("errors") or []}
            if reasons & {"quotaExceeded", "dailyLimitExceeded"}:
                raise SocialError("YouTube: исчерпана дневная квота ключа — повторим завтра")
            if reasons & {"keyInvalid", "badRequest"} and "key" in str(err.get("message", "")).lower():
                raise SocialError("YouTube не принял ключ — проверьте YOUTUBE_API_KEY")
            if reasons & {"accessNotConfigured", "forbidden"}:
                raise SocialError("YouTube: для ключа не включён YouTube Data API v3 (Google Cloud → «Библиотека»)")
            raise SocialError(f"YouTube: HTTP {resp.status_code} — {err.get('message', '')[:200]}")
        return data

    def channel(self, value: str) -> tuple[Account, str]:
        """Канал и id плейлиста его загрузок."""
        data = self._get("channels", part="snippet,statistics,contentDetails", **channel_ref(value))
        items = data.get("items") or []
        if not items:
            raise SocialError(f"YouTube: канал «{value}» не найден")
        ch = items[0]
        st, sn = ch.get("statistics") or {}, ch.get("snippet") or {}
        handle = sn.get("customUrl") or ch["id"]
        acc = Account("youtube", ch["id"], sn.get("title") or handle,
                      f"https://www.youtube.com/{handle if handle.startswith('@') else 'channel/' + ch['id']}",
                      None if st.get("hiddenSubscriberCount") else _int(st.get("subscriberCount")),
                      {"views_total": _int(st.get("viewCount")), "videos_total": _int(st.get("videoCount"))})
        return acc, ((ch.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads", "")

    def videos(self, uploads: str, since: date) -> list[Post]:
        ids, token = [], None
        while uploads and len(ids) < MAX_VIDEOS:
            data = self._get("playlistItems", part="contentDetails", playlistId=uploads, maxResults=50,
                             **({"pageToken": token} if token else {}))
            older = False
            for it in data.get("items") or []:
                cd = it.get("contentDetails") or {}
                published = cd.get("videoPublishedAt")
                if published and datetime.fromisoformat(published).date() < since:
                    older = True
                    continue
                ids.append(cd.get("videoId"))
            token = data.get("nextPageToken")
            if older or not token:
                break
        out = []
        for i in range(0, len(ids), 50):
            data = self._get("videos", part="snippet,statistics,contentDetails", id=",".join(x for x in ids[i:i + 50] if x))
            for v in data.get("items") or []:
                sn, st = v.get("snippet") or {}, v.get("statistics") or {}
                seconds = _seconds((v.get("contentDetails") or {}).get("duration"))
                out.append(Post(post_id=v["id"], published_at=datetime.fromisoformat(sn["publishedAt"]),
                                title=sn.get("title") or "видео", url=f"https://www.youtube.com/watch?v={v['id']}",
                                views=_int(st.get("viewCount")), likes=_int(st.get("likeCount")),
                                comments=_int(st.get("commentCount")),
                                kind="short" if seconds is not None and seconds <= 180 else "video",
                                extra={"seconds": seconds}))
        return out


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None

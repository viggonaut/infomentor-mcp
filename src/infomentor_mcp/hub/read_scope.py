"""Network allowlist for the authenticated school-data transport."""

import re
from urllib.parse import parse_qs

import httpx

from infomentor_mcp.errors import UnsafeRedirectError

READ_POSTS = {
    "/NotificationApp/NotificationApp/GetNotifications",
    "/Communication/News/GetNewsList",
    "/calendarv2/calendarv2/getentries",
    "/calendarv2/calendarv2/getattachments",
    "/classlist/classlist/appData",
    "/ClassList/classlist/GetPupil",
}
PUPIL_SWITCH = re.compile(r"/Account/PupilSwitcher/SwitchPupil/[A-Za-z0-9_-]+")
ATTACHMENT = re.compile(r"/Resources/Resource/Download/[0-9]+")


def check_read_request(request: httpx.Request) -> None:
    url = request.url
    if (
        url.scheme == "https"
        and url.host == "hub.infomentor.se"
        and url.port is None
        and not url.userinfo
    ):
        if request.method == "POST" and url.path in READ_POSTS and not url.query:
            return
        if request.method == "GET":
            if not url.query and (url.path == "/" or PUPIL_SWITCH.fullmatch(url.path)):
                return
            if ATTACHMENT.fullmatch(url.path):
                query = parse_qs(url.query.decode("ascii"))
                if (
                    query.keys() == {"api", "ModuleType", "ConnectionId"}
                    and query["api"] == ["IM2"]
                    and query["ModuleType"] in (["NewsItem"], ["Calendar"])
                    and len(query["ConnectionId"]) == 1
                ):
                    return
    raise UnsafeRedirectError("School publisher blocked a request outside its Hub read scope.")

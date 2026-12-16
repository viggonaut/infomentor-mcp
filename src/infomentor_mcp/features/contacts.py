"""Hub classlist contacts (classes, teachers, school contacts, and shared classmate parents)."""

from __future__ import annotations

import httpx

from infomentor_mcp.errors import HubReadRedirected, UnexpectedInfoMentorResponse
from infomentor_mcp.hub.hub import Hub
from infomentor_mcp.models import ClassmateContact, ContactsDirectory, ParentContact


class Contacts:
    PATH = "/classlist/classlist/appData"
    PUPIL_PATH = "/ClassList/classlist/GetPupil"
    MAX_CLASSMATES = 80

    def __init__(self, hub: Hub) -> None:
        self.hub = hub

    def read_selected(self, *, include_classmates: bool = True) -> ContactsDirectory:
        """Read classes, teachers, school contacts, and classmate parents for selected pupil."""
        response = self.hub.transport.post(self.PATH, {}, form=True)
        try:
            payload = response.json()
        except ValueError:
            raise UnexpectedInfoMentorResponse(
                "Contacts response did not contain valid JSON."
            ) from None
        directory = ContactsDirectory.from_hub(payload)
        if include_classmates:
            directory.classmates = self._read_classmates(payload)
        return directory

    def _read_classmates(self, payload: dict) -> list[ClassmateContact]:
        groups = payload.get("groupConfig")
        if not isinstance(groups, list):
            return []
        classmates: list[ClassmateContact] = []
        fetched = 0
        for group in groups:
            if not isinstance(group, dict):
                continue
            if group.get("isStaffGroup") is True or group.get("id") == -1:
                continue
            raw_title = group.get("title")
            class_name = " ".join(raw_title.split()) if isinstance(raw_title, str) else ""
            items = group.get("items") if isinstance(group.get("items"), list) else []
            for item in items:
                if fetched >= self.MAX_CLASSMATES:
                    return classmates
                if not isinstance(item, dict):
                    continue
                pupil_id = item.get("id")
                raw_name = item.get("name")
                pupil_name = " ".join(raw_name.split()) if isinstance(raw_name, str) else ""
                if (
                    pupil_id is None
                    or isinstance(pupil_id, bool)
                    or not isinstance(pupil_id, (int, str))
                    or not pupil_name
                ):
                    continue
                fetched += 1
                parents = self._read_pupil_parents(pupil_id, item.get("establishmentId"))
                classmates.append(
                    ClassmateContact(
                        class_name=class_name or "Class",
                        pupil=pupil_name,
                        parents=parents,
                    )
                )
        classmates.sort(key=lambda item: (item.class_name.casefold(), item.pupil.casefold()))
        return classmates

    def _read_pupil_parents(
        self, pupil_id: int | str, establishment_id: object,
    ) -> list[ParentContact]:
        try:
            response = self.hub.transport.post(
                self.PUPIL_PATH, {"id": pupil_id, "establishmentId": establishment_id},
            )
            data = response.json()
        except (HubReadRedirected, httpx.HTTPError, ValueError):
            return []
        if not isinstance(data, dict) or not isinstance(data.get("parents"), list):
            return []
        parents: list[ParentContact] = []
        for row in data["parents"]:
            if not isinstance(row, dict):
                continue
            name = (
                " ".join(row["name"].split())
                if row.get("canViewName") is not False
                and isinstance(row.get("name"), str)
                and row["name"].strip()
                else None
            )
            relation = (
                " ".join(row["relation"].split())
                if row.get("canViewRelationship") is not False
                and isinstance(row.get("relation"), str)
                and row["relation"].strip()
                else None
            )
            mobile = (
                " ".join(row["mobile"].split())
                if isinstance(row.get("mobile"), str)
                and row["mobile"].strip()
                else None
            )
            phone = (
                " ".join(row["phone"].split())
                if row.get("canViewPhone") is not False
                and isinstance(row.get("phone"), str)
                and row["phone"].strip()
                else None
            )
            address = (
                " ".join(row["address"].split())
                if row.get("canViewAddresses") is not False
                and isinstance(row.get("address"), str)
                and row["address"].strip()
                else None
            )
            can_email = row.get("canEmail") is True
            if any((name, relation, mobile, phone, address)):
                parents.append(
                    ParentContact(
                        name=name,
                        relation=relation,
                        mobile=mobile,
                        phone=phone,
                        address=address,
                        can_email=can_email,
                    )
                )
        return parents

# -*- coding: utf-8 -*-
"""
Per-module access for logged-in users.

A module (today only "career") is reachable when its feature flag is on and
the user may use it: the admin always may, anyone else needs
`users.roles[<module>] is True`. An invite only has to set that role (see
docs/career/E0_ASSESSMENT.md sections 7-8).

The user row is read on every request, not taken from the session, so
revoking a role or deactivating a user takes effect at once. Every refusal
is a 404: a user without access can't tell the module exists.

Routes take the user ID only from the returned ModuleUser, never from the
URL, form or body. Every query on module data filters on it.

Author:
    Mike Ryan
    MIT Licensed
"""

from dataclasses import dataclass

from fastapi import HTTPException, Request
from sqlalchemy import Select

from ..db_tables import Users
from ..resources import db_ops
from ..settings import settings
from .db_guards import safe_record
from .login_required import check_login

# module name -> the settings flag that switches it on
MODULE_FLAGS = {"career": "career_enabled"}


@dataclass(frozen=True)
class ModuleUser:
    """The logged-in user a module request runs as."""

    user_id: str
    is_admin: bool
    timezone: str | None


def module_enabled(module: str) -> bool:
    return getattr(settings, MODULE_FLAGS[module], False) is True


def user_has_module(user, module: str) -> bool:
    """The admin always has access; anyone else needs roles[module] is True."""
    if user is None or not user.is_active or user.is_locked:
        return False
    if user.is_admin:
        return True
    roles = user.roles if isinstance(user.roles, dict) else {}
    return roles.get(module) is True


def require_module(module: str):
    """
    Builds a FastAPI dependency that checks the login, the flag and the
    user's access, and returns a ModuleUser.

    The flag is checked before the login, so with the module off the route
    is a 404 for everyone, logged in or not.
    """
    if module not in MODULE_FLAGS:
        raise ValueError(f"unknown module: {module}")

    async def dependency(request: Request) -> ModuleUser:
        if not module_enabled(module):
            raise HTTPException(status_code=404)
        user_info = await check_login(request)
        user = safe_record(
            await db_ops.read_one_record(
                query=Select(Users).where(Users.pkid == user_info["user_identifier"])
            )
        )
        if not user_has_module(user, module):
            raise HTTPException(status_code=404)
        return ModuleUser(
            user_id=user.pkid, is_admin=bool(user.is_admin), timezone=user.my_timezone
        )

    return dependency


def nav_has_module(request: Request, module: str) -> bool:
    """
    Whether the sidebar shows a module's links. Read from the session, so
    it can't query the database on every page. The route dependency above
    still makes the real decision.
    """
    if not module_enabled(module) or not request.session.get("user_identifier"):
        return False
    if request.session.get("is_admin") is True:
        return True
    roles = request.session.get("roles")
    return isinstance(roles, dict) and roles.get(module) is True

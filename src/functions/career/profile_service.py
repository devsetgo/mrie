# -*- coding: utf-8 -*-
"""
Career profile storage: drafts, wizard state and approved versions.

A VersionedStore over career_profiles / career_profile_versions; see
versioned_store.py for the shared behaviour and the isolation rules.

Author:
    Mike Ryan
    MIT Licensed
"""

from ...db_tables import CareerProfiles, CareerProfileVersions
from .profile_domain import SCHEMA_VERSION, CareerProfileV1, load_profile
from .versioned_store import VersionedStore

profile_store: VersionedStore[CareerProfileV1] = VersionedStore(
    CareerProfiles,
    CareerProfileVersions,
    json_column="encrypted_profile_json",
    parent_column="profile_id",
    load=load_profile,
    schema_version=SCHEMA_VERSION,
)

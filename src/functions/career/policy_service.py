# -*- coding: utf-8 -*-
"""
Search policy storage: a VersionedStore over career_policies /
career_policy_versions (see versioned_store.py).

Author:
    Mike Ryan
    MIT Licensed
"""

from ...db_tables import CareerPolicies, CareerPolicyVersions
from .policy_domain import SCHEMA_VERSION, SearchPolicyV1, load_policy
from .versioned_store import VersionedStore

policy_store: VersionedStore[SearchPolicyV1] = VersionedStore(
    CareerPolicies,
    CareerPolicyVersions,
    json_column="encrypted_policy_json",
    parent_column="policy_id",
    load=load_policy,
    schema_version=SCHEMA_VERSION,
)

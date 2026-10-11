from uuid import uuid4
from types import SimpleNamespace
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from app.lead_management.party_merge import MergeBody,EDGES,HISTORICAL
from app.lead_management.parties import admin


def test_merge_rejects_self_and_invalid_candidate():
    party=str(uuid4())
    with pytest.raises(ValidationError):MergeBody(winnerId=party,loserId=party)
    with pytest.raises(ValidationError):MergeBody(winnerId=party,loserId=str(uuid4()),candidateId='invalid')


def test_advisor_cannot_run_dedup_or_merge():
    with pytest.raises(HTTPException) as error:admin(SimpleNamespace(role='advisor'))
    assert error.value.status_code==403


def test_merge_mapping_includes_new_business_links_but_preserves_pair_history():
    for edge in [('app_user','party_id'),('learner_profile','party_id'),('attendance','party_id'),('campaign_recipient','party_id'),('tw_conversation','party_id'),('media_asset','uploaded_by')]:assert edge in EDGES and edge not in HISTORICAL
    assert ('party_merge_log','loser_party_id') in HISTORICAL
    assert ('party_duplicate_candidate','party_a_id') in HISTORICAL

from types import SimpleNamespace as S
from unittest.mock import Mock
from decimal import Decimal
import pytest
from fastapi import HTTPException
from app.crm_linking import link_enrollment


def test_existing_fee_record_is_linked_without_resetting_payments():
    row=S(userId=None,enrollmentId=None,status='LEAD',phoneNumber='Not provided',
          totalFee=Decimal('10000'),paid=Decimal('2500'),due=Decimal('7500'),dueDate='2026-12-01',notes='Agreed fee')
    db=Mock();db.scalars.return_value.all.return_value=[row]
    result=link_enrollment(db,S(id=9),S(id='trainee',email='test@example.com'),S(id=6),'+12025550146')
    assert result is row and row.userId=='trainee' and row.enrollmentId==9
    assert (row.totalFee,row.paid,row.due,row.dueDate,row.notes)==(10000,2500,7500,'2026-12-01','Agreed fee')
    assert row.status=='ENROLLED' and row.phoneNumber=='+12025550146'
    db.add.assert_not_called()


def test_ambiguous_fee_records_are_not_silently_relinked():
    db=Mock();db.scalars.return_value.all.return_value=[S(enrollmentId=None,userId=None),S(enrollmentId=None,userId=None)]
    with pytest.raises(HTTPException) as error:
        link_enrollment(db,S(id=9),S(id='trainee',email='test@example.com'),S(id=6))
    assert error.value.status_code==409
    db.add.assert_not_called()

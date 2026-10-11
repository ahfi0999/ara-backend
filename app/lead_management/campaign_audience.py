"""Bound SQL audience filters using the existing UI field catalog."""
import json
from datetime import datetime
from decimal import Decimal,InvalidOperation
from pathlib import Path
from typing import Any,Literal
from pydantic import BaseModel,Field,model_validator
from sqlalchemy import text

FIELDS=json.loads(Path(__file__).with_name('audience_fields.json').read_text())
Operator=Literal['is','is_not','contains','not_contains','starts_with','ends_with','gt','gte','lt','lte','between','is_any_of','is_none_of','is_empty','is_not_empty']


def normalize(value,kind):
    if value is None or value=='':return None
    if isinstance(value,(dict,list,bool)):raise ValueError('Invalid audience value')
    if kind=='number':
        try:
            number=Decimal(str(value))
            if not number.is_finite():raise ValueError('Invalid audience number')
            return number
        except InvalidOperation:raise ValueError('Invalid audience number') from None
    if kind=='date':
        try:return datetime.fromisoformat(str(value).replace('Z','+00:00'))
        except ValueError:raise ValueError('Invalid audience date') from None
    value=str(value)
    if len(value)>2000:raise ValueError('Audience value is too long')
    return value


class Rule(BaseModel):
    fieldKey:str
    operator:Operator
    value:Any=None

    @model_validator(mode='after')
    def valid(self):
        if self.fieldKey not in FIELDS:raise ValueError('Unknown audience field')
        kind=FIELDS[self.fieldKey]['kind']
        if self.operator in ('contains','not_contains','starts_with','ends_with') and kind!='text':raise ValueError('Text matching requires a text field')
        if self.operator in ('is_empty','is_not_empty'):return self
        if self.operator in ('is_any_of','is_none_of','between'):
            if not isinstance(self.value,list) or not 1<=len(self.value)<=100 or (self.operator=='between' and len(self.value)!=2):raise ValueError('Invalid audience value list')
            values=self.value
        else:values=[self.value]
        for value in values:normalize(value,kind)
        return self


class Audience(BaseModel):
    combinator:Literal['and','or']='and'
    rules:list[Rule]=Field(default_factory=list,max_length=50)


def where(audience):
    params={};parts=[]
    for index,rule in enumerate(audience.rules):
        col=FIELDS[rule.fieldKey]['expr'];kind=FIELDS[rule.fieldKey]['kind'];op=rule.operator
        def bind(value):
            key=f'r{index}_{len(params)}';params[key]=normalize(value,kind);return ':'+key
        if op in ('is_empty','is_not_empty'):
            condition=f" OR {col}=''" if op=='is_empty' and kind=='text' else f" AND {col}<>''" if kind=='text' else ''
            fragment=f"({col} IS {'NOT ' if op=='is_not_empty' else ''}NULL{condition})"
        elif op in ('is_any_of','is_none_of'):
            values=','.join(bind(value) for value in rule.value)
            fragment=f'{col} IN ({values})' if op=='is_any_of' else f'({col} IS NULL OR {col} NOT IN ({values}))'
        elif op=='between':fragment=f'{col} BETWEEN {bind(rule.value[0])} AND {bind(rule.value[1])}'
        elif op in ('contains','not_contains','starts_with','ends_with'):
            value=str(rule.value or '');pattern=('%' if op!='starts_with' else '')+value+('%' if op!='ends_with' else '')
            key=f'r{index}_{len(params)}';params[key]=pattern;bound=':'+key
            fragment=f'{col} ILIKE {bound}' if op!='not_contains' else f'({col} IS NULL OR {col} NOT ILIKE {bound})'
        else:
            operator={'is':'=','is_not':'IS DISTINCT FROM','gt':'>','gte':'>=','lt':'<','lte':'<='}[op]
            fragment=f'{col} {operator} {bind(rule.value)}'
        parts.append(fragment)
    return '('+f' {audience.combinator.upper()} '.join(parts)+')' if parts else 'TRUE',params


def resolve(session,tenant,audience,limit=5000):
    predicate,params=where(audience)
    rows=session.execute(text(f'''SELECT p.id AS "partyId",wi.id AS "workItemId",wi.number AS "leadNumber",p.name,p.phone,l.program,l.stage
        FROM lead l JOIN work_item wi ON wi.id=l.work_item_id AND wi.tenant_id=l.tenant_id
        JOIN party p ON p.id=wi.party_id AND p.tenant_id=wi.tenant_id
        WHERE l.tenant_id=:tenant AND EXISTS(SELECT 1 FROM party_role pr WHERE pr.tenant_id=:tenant AND pr.party_id=p.id AND pr.role='lead' AND pr.valid_to IS NULL)
        AND {predicate} ORDER BY wi.created_at DESC LIMIT :limit'''),dict(params,tenant=tenant,limit=limit)).mappings().all()
    return [dict(row) for row in rows]

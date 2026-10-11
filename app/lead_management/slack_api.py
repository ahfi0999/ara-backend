"""Bounded Slack Web API calls, compatible with the existing CRM integration."""
import re
import httpx
from fastapi import HTTPException


def call_api(method,token,body=None,params=None):
    if not re.fullmatch(r'[a-zA-Z]+\.[a-zA-Z]+',method):raise ValueError('Invalid Slack API method')
    try:
        with httpx.Client(timeout=10,follow_redirects=False) as client:
            response=client.request('GET' if body is None else 'POST','https://slack.com/api/'+method,
                headers={'Authorization':'Bearer '+token},params=params,json=body)
    except httpx.HTTPError:
        raise HTTPException(502,'Slack request failed or timed out') from None
    if response.status_code==429:
        retry=response.headers.get('retry-after','30')
        retry=retry if retry.isdigit() else '30'
        raise HTTPException(429,f'Slack rate-limited; retry after {retry}s',headers={'Retry-After':retry})
    try:payload=response.json()
    except ValueError:raise HTTPException(502,'Slack returned an invalid response') from None
    if not isinstance(payload,dict) or not payload.get('ok') or not response.is_success:
        code=payload.get('error','unknown') if isinstance(payload,dict) else 'unknown'
        code=code if isinstance(code,str) and re.fullmatch(r'[a-z0-9_]{1,100}',code) else 'unknown'
        raise HTTPException(502,'Slack '+method+': '+code)
    return payload


def all_items(token,kind):
    method,key=('conversations.list','channels') if kind=='channel' else ('users.list','members')
    result=[];cursor='';seen=set()
    for _ in range(50):
        params={'limit':'1000'}
        if kind=='channel':params.update(types='public_channel,private_channel',exclude_archived='true')
        if cursor:params['cursor']=cursor
        payload=call_api(method,token,params=params)
        items=payload.get(key)
        if not isinstance(items,list):raise HTTPException(502,'Slack directory response was invalid')
        result.extend(items)
        cursor=(payload.get('response_metadata') or {}).get('next_cursor') or ''
        if not cursor:return result
        if cursor in seen:raise HTTPException(502,'Slack directory pagination repeated a cursor')
        seen.add(cursor)
    raise HTTPException(502,'Slack directory exceeded the supported page limit')


def post_destination(token,destination,payload):
    channel=destination['id']
    if destination['kind']=='user':
        opened=call_api('conversations.open',token,{'users':channel})
        channel=(opened.get('channel') or {}).get('id')
        if not channel:raise HTTPException(502,'Slack did not return a direct-message channel')
    body=dict(channel=channel,text=payload['text'],blocks=payload['blocks'])
    try:result=call_api('chat.postMessage',token,body)
    except HTTPException as error:
        if destination['kind']!='channel' or not error.detail.endswith(': not_in_channel'):raise
        try:call_api('conversations.join',token,{'channel':channel})
        except HTTPException as join_error:
            if join_error.detail.endswith(': method_not_supported_for_channel_type'):
                raise HTTPException(502,'Invite the Slack bot to this private channel and try again.') from None
            raise
        result=call_api('chat.postMessage',token,body)
    return dict(channelId=result.get('channel',channel),ts=result.get('ts'))

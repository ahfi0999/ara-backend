from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[1] / '.env',
        extra='ignore',
    )
    # Sign-in: our own accounts, sessions and password emails (app/identity_local.py, app/auth_local.py).
    auth_jwt_secret: str = ''  # signs our access tokens and password links; at least 32 characters
    auth_access_minutes: int = 15  # access token lifetime; the session renews it silently
    auth_session_days: int = 30  # a session ends after this many days even when in use
    app_base_url: str = ''  # the LMS web address used in emailed links, e.g. https://lms.example.com
    # 2-step login (app/two_step.py): accounts with these roles must use an authenticator app;
    # everyone else can turn it on from their profile. Comma-separated role names.
    auth_two_step_roles: str = 'admin'
    # Encrypts the authenticator secrets kept in the database. Empty: derived from AUTH_JWT_SECRET.
    # Set it separately so that changing AUTH_JWT_SECRET does not disconnect everyone's app.
    auth_two_step_key: str = ''
    # Shared with the web app's server (its VISITOR_FORWARD_KEY), which sends it with each
    # visitor's address. Sign-in limits trust a passed-on address only when this key comes with
    # it; anyone calling the API directly is counted by the address they connect from.
    visitor_forward_key: str = ''
    # Account emails: saved as .eml files in this folder instead of being sent (local testing).
    email_capture_dir: str = ''
    ses_region: str = ''  # send account emails through Amazon SES in this region (EMAIL_FROM is the sender)
    support_email: str = ''  # shown in the footer of account emails when set
    lms_database_url: str = ''
    lead_management_app_database_url: str = ''
    lead_management_tenant_id: str = ''
    lead_management_web_app_url: str = 'http://localhost:3001/admin/lead-management'
    aws_region: str = ''
    aws_s3_bucket: str = ''
    aws_access_key_id: str = ''
    aws_secret_access_key: str = ''
    aws_session_token: str = ''
    mode: str = 'production'
    upload_ticket_secret: str = ''
    resend_api_key: str = ''
    email_from: str = ''
    zoom_client_id: str = ''
    zoom_client_secret: str = ''
    zoom_redirect_uri: str = ''
    zoom_token_encryption_key: str = ''
    zoom_webhook_secret_token: str = ''
    # Class recordings: Zoom cloud recordings are copied to Vimeo and shown to the batch.
    vimeo_access_token: str = ''
    vimeo_embed_domains: str = 'localhost'  # comma-separated hosts allowed to embed the videos
    recording_sync_minutes: int = 0  # >0 runs the recording check in-process every N minutes
    recording_lookback_days: int = 30
    openai_api_key: str = ''
    openai_inbox_model: str = 'gpt-5.6-terra'
    inbox_ai_assist_enabled: str = ''
    twilio_account_sid: str = ''
    twilio_auth_token: str = ''
    twilio_sms_from: str = ''
    twilio_whatsapp_from: str = ''
    twilio_webhook_url: str = ''
    slack_client_id: str = ''
    slack_client_secret: str = ''
    slack_redirect_uri: str = ''
    slack_state_secret: str = ''
    google_client_id: str = ''
    google_client_secret: str = ''
    google_redirect_uri: str = ''
    google_state_secret: str = ''
    gmail_shared_account_email: str = ''
    gmail_internal_domain: str = ''
    gmail_sync_mode: str = 'known_contacts'
    gmail_sync_bulk: str = ''
    exotel_sid: str = ''
    exotel_api_key: str = ''
    exotel_api_token: str = ''
    exotel_subdomain: str = 'api.in.exotel.com'
    exotel_virtual_number: str = ''
    exotel_webhook_base_url: str = ''
    exotel_fallback_agent_number: str = ''
    exotel_allowed_ips: str = ''
    blob_read_write_token: str = ''
    intake_api_key: str = ''
    lead_public_base_url: str = ''
    lead_connection_encryption_key: str = ''
    interakt_webhook_secret: str = ''
    meta_app_secret: str = ''
    meta_verify_token: str = ''
    meta_whatsapp_business_account_id: str = ''
    meta_whatsapp_phone_number_id: str = ''
    meta_page_id: str = ''
    meta_page_access_token: str = ''
    meta_lead_form_ids: str = ''
    meta_graph_version: str = ''
    cron_secret: str = ''
    anthropic_api_key: str = ''
    anthropic_model: str = ''
    anthropic_base_url: str = 'https://api.anthropic.com'


@lru_cache
def get_settings() -> Settings:
    return Settings()

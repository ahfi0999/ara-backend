"""AWS Lambda entry point; HTTP authentication stays in the FastAPI routes.

The continuous CRM recording worker needs a separate worker service and is
intentionally not started for request-scoped Lambda invocations.
"""
from mangum import Mangum

from .main import app

handler = Mangum(app, lifespan='off')

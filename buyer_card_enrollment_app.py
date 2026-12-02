"""Dedicated ingress for the one-buyer card-page pilot; excludes the shared app and its startup work."""
from fastapi import FastAPI

from routes.buyer_card_enrollment import router

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
app.include_router(router)

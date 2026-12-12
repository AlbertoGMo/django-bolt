"""A Bolt API that reads ``urlpatterns`` during its own import.

The URLconf cannot include this API yet, because ``api`` does not exist while
this module imports. It must return an empty URLconf without caching it.
"""

from django_bolt import BoltAPI
from django_bolt.urls import urlpatterns

PATTERNS_AT_IMPORT = list(urlpatterns)

api = BoltAPI()


@api.get("/ping", name="ping")
def ping():
    return {"ok": True}

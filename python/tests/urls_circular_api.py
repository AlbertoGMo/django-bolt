"""A Bolt API that imports a ``django_bolt.urls`` helper during its own import.

Regression module for the circular import of ``django_bolt.urls``: when the
module built ``urlpatterns`` at import time, importing it here re-imported this
module before ``api`` existed.
"""

from django_bolt import BoltAPI
from django_bolt.urls import reverse

api = BoltAPI()


@api.get("/ping", name="ping")
def ping():
    return {"next": reverse("ping")}

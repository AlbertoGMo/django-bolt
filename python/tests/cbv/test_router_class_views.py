import pytest

from django_bolt import APIView, BoltAPI, Router, ViewSet, action
from django_bolt.testing import TestClient


def test_router_view_registers_api_view_under_router():
    router = Router(prefix="/things")

    @router.view("/hello")
    class HelloView(APIView):
        async def get(self, request):
            return {"hello": "world"}

        async def post(self, request):
            return {"ok": True}

    api = BoltAPI()
    api.include_router(router)
    client = TestClient(api)

    assert client.get("/things/hello").json() == {"hello": "world"}
    assert client.post("/things/hello").json() == {"ok": True}


def test_router_viewset_registers_crud_and_action_under_router():
    router = Router(prefix="/items")

    @router.viewset("/widgets")
    class WidgetViewSet(ViewSet):
        async def list(self, request):
            return [{"id": 1}]

        async def retrieve(self, request, pk: int):
            return {"id": pk}

        @action(methods=["POST"], detail=True)
        async def activate(self, request, pk: int):
            return {"id": pk, "active": True}

    api = BoltAPI()
    api.include_router(router)
    client = TestClient(api)

    assert client.get("/items/widgets").json() == [{"id": 1}]
    assert client.get("/items/widgets/1").json() == {"id": 1}
    assert client.post("/items/widgets/1/activate").json() == {"id": 1, "active": True}


def test_router_viewset_nested_router_prefixes_apply_once():
    parent = Router(prefix="/v1")
    child = Router(prefix="/users")
    parent.include_router(child)

    @child.view("/me")
    class MeView(APIView):
        async def get(self, request):
            return {"ok": True}

    @child.viewset("/widgets")
    class WidgetViewSet(ViewSet):
        async def list(self, request):
            return []

        @action(methods=["GET"], detail=False)
        async def active(self, request):
            return []

    api = BoltAPI(prefix="/api")
    api.include_router(parent, prefix="/extra")
    client = TestClient(api)

    assert client.get("/api/extra/v1/users/me").json() == {"ok": True}
    assert client.get("/api/extra/v1/users/widgets").json() == []
    assert client.get("/api/extra/v1/users/widgets/active").json() == []


def test_router_view_is_not_boltapi_inheritance():
    assert not issubclass(APIView, BoltAPI)
    assert issubclass(ViewSet, APIView)
    assert not issubclass(ViewSet, BoltAPI)


def test_router_view_rejects_custom_action():
    router = Router()

    with pytest.raises(ValueError, match="api.view"):

        @router.view("/things")
        class ThingView(APIView):
            async def get(self, request):
                return {}

            @action(methods=["GET"], detail=False)
            async def extra(self, request):
                return {}

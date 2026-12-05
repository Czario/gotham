"""Integration fixtures: real MongoDB / Redis via Docker (testcontainers).

* ``real_mongo`` — a ``pymongo.MongoClient`` for a throwaway database.
  Uses ``TEST_MONGODB_URI`` if set (never the app's ``MONGODB_URI``), else
  starts ``mongo:7`` in Docker.  Skips when neither is available.
* ``real_redis`` — same for Redis (``TEST_REDIS_URL`` or ``redis:7-alpine``).

Containers are session-scoped and removed at the end of the run.  Ryuk (the
testcontainers reaper) is disabled so no extra image is pulled.
"""

from __future__ import annotations

import os
import uuid

import pytest

os.environ.setdefault("TESTCONTAINERS_RYUK_DISABLED", "true")


def _docker_available() -> bool:
    try:
        import docker

        docker.from_env().ping()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture(scope="session")
def _mongo_uri():
    if os.getenv("TEST_MONGODB_URI"):
        yield os.environ["TEST_MONGODB_URI"]
        return
    if not _docker_available():
        pytest.skip("no TEST_MONGODB_URI and Docker is not available")
    from testcontainers.mongodb import MongoDbContainer

    with MongoDbContainer("mongo:7") as mongo:
        yield mongo.get_connection_url()


@pytest.fixture
def real_mongo(_mongo_uri):
    from pymongo import MongoClient

    client = MongoClient(_mongo_uri, serverSelectionTimeoutMS=5000)
    name = f"gotham_it_{uuid.uuid4().hex[:8]}"
    yield client, client[name]
    client.drop_database(name)
    client.close()


@pytest.fixture(scope="session")
def _redis_url():
    if os.getenv("TEST_REDIS_URL"):
        yield os.environ["TEST_REDIS_URL"]
        return
    if not _docker_available():
        pytest.skip("no TEST_REDIS_URL and Docker is not available")
    from testcontainers.redis import RedisContainer

    with RedisContainer("redis:7-alpine") as redis:
        yield f"redis://{redis.get_container_host_ip()}:{redis.get_exposed_port(6379)}/0"


@pytest.fixture
def real_redis(_redis_url):
    from redis import Redis

    client = Redis.from_url(_redis_url, decode_responses=True)
    client.flushdb()
    yield client
    client.flushdb()
    client.close()


@pytest.fixture(
    params=[
        "fakeredis",
        pytest.param(
            "container", marks=[pytest.mark.requires_docker, pytest.mark.slow]
        ),
    ]
)
def any_redis(request, fake_redis):
    """Run a test against both the in-memory fake and a real Redis."""
    if request.param == "fakeredis":
        return fake_redis
    return request.getfixturevalue("real_redis")

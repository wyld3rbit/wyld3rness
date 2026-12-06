"""The boundary probe's checks, on canned mount tables and environments."""

from wyld3rness.loop.boundary import answers, mounts, runtime_access, unexpected_mounts

MOUNTINFO = """\
600 500 0:50 / / ro,relatime - overlay overlay rw
601 600 0:52 / /proc rw - proc proc rw
602 600 0:53 / /dev rw - tmpfs tmpfs rw
603 600 0:60 /oncall.key /run/gateway/oncall.key ro - virtiofs mount0 rw
604 600 0:60 /oncall /run/bao/callers/oncall ro - virtiofs mount0 rw
605 600 0:61 / /tmp rw - tmpfs tmpfs rw
"""
GIVEN = ["/run/gateway/oncall.key", "/run/bao/callers/oncall"]


def test_only_the_given_mounts_pass() -> None:
    assert unexpected_mounts(mounts(MOUNTINFO), GIVEN) == []


def test_the_vault_folder_or_another_key_is_named() -> None:
    leaked = MOUNTINFO + "606 600 0:60 /.bao /run/bao ro - virtiofs mount0 rw\n"
    leaked += "607 600 0:60 /eval.key /run/gateway/eval.key ro - virtiofs mount0 rw\n"
    assert unexpected_mounts(mounts(leaked), GIVEN) == ["/run/bao", "/run/gateway/eval.key"]


def test_a_runtime_socket_or_address_is_found() -> None:
    assert runtime_access({}, exists=lambda p: False) == []
    assert runtime_access({"DOCKER_HOST": "tcp://host:2375"}, exists=lambda p: p == "/var/run/docker.sock") == [
        "/var/run/docker.sock",
        "DOCKER_HOST=tcp://host:2375",
    ]


def test_a_name_that_does_not_resolve_does_not_answer() -> None:
    assert not answers("no-such-host.invalid:8200", timeout=1)


def test_an_allowed_mount_from_the_wrong_host_path_is_named() -> None:
    """The vault's whole folder mounted where the agent's token belongs passes the mount-point check, not this one."""
    from wyld3rness.loop.boundary import sources, wrong_sources

    swapped = MOUNTINFO.replace("/oncall /run/bao/callers/oncall", "/.bao /run/bao/callers/oncall")
    expected = {"/run/gateway/oncall.key": "/oncall.key", "/run/bao/callers/oncall": "/callers/oncall"}
    assert wrong_sources(sources(MOUNTINFO.replace("/oncall /run", "/x/callers/oncall /run")), expected) == []
    assert wrong_sources(sources(swapped), expected) == ["/run/bao/callers/oncall from /.bao"]

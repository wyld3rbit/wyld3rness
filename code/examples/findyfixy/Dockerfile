# The actuator's image: the harness and FindyFixy's code, with the harness's dependencies only.
#
# The actuator imports the harness, FindyFixy's rules and its environment's apply, which use
# Python's standard library and pydantic (measured with `python -X importtime`), so the image needs
# none of FindyFixy's model, retrieval or database packages. The requirements are exported from
# uv.lock with hashes by `make up` (.actuator-requirements.txt, git-ignored), and pip refuses any
# file whose hash differs. The source keeps the repository's layout because findyfixy/paths.py
# finds its files from where its code sits.
#
# Base: the same pinned and patched Python image as simprod's services (examples/simprod/Dockerfile,
# scanned with Grype before first use).
FROM python:3.13.18-slim-trixie@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90

RUN apt-get update \
 && apt-get install -y --no-install-recommends --only-upgrade \
      zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u1 \
      libc6=2.41-12+deb13u5 \
      libc-bin=2.41-12+deb13u5 \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --system --uid 10001 --no-create-home findyfixy

# No bytecode files (the root filesystem is read-only at run time) and no buffered output.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PYTHONPATH=/repo/code/src:/repo/code/examples/findyfixy/src

COPY examples/findyfixy/.actuator-requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --no-deps --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt

COPY src/wyld3rness /repo/code/src/wyld3rness
COPY examples/findyfixy/src/findyfixy /repo/code/examples/findyfixy/src/findyfixy

USER findyfixy

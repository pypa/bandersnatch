ARG PY_VERSION=3.14

FROM python:${PY_VERSION} AS base

FROM base AS builder
ARG PY_VERSION
ARG WITH_S3

RUN mkdir /install
WORKDIR /install
RUN pip install --target="/install" --upgrade pip setuptools wheel
ADD requirements_s3.txt /install
ADD requirements.txt /install
RUN if [ ! -z "$WITH_S3" ] \
     ; then \
     pip install --target="/install" \
        -r requirements.txt \
        -r requirements_s3.txt \
     ; else \
     pip install --target="/install" \
        -r requirements.txt \
     ; fi



FROM python:${PY_VERSION}-slim
ENV LANG=C.UTF-8
ENV LC_ALL=C.UTF-8

ARG PY_VERSION
ARG WITH_S3

COPY --from=builder /install /usr/local/lib/python${PY_VERSION}/site-packages
RUN mkdir /bandersnatch && mkdir /conf && chmod 777 /conf
WORKDIR /bandersnatch
COPY setup.cfg /bandersnatch
COPY setup.py /bandersnatch
COPY README.md /bandersnatch
COPY LICENSE /bandersnatch
COPY src /bandersnatch/src
COPY requirements_resolver.txt /bandersnatch
# The resolver extra (uv) is always installed, so [allowlist]
# resolve_dependencies works out of the box. uv is pinned like the other
# requirements, and installed here rather than in the builder so its binary
# lands in /usr/local/bin.
RUN if [ ! -z "$WITH_S3" ] \
     ; then \
     pip --no-cache-dir install -r /bandersnatch/requirements_resolver.txt \
        /bandersnatch/[s3,resolver] \
     ; else \
     pip --no-cache-dir install -r /bandersnatch/requirements_resolver.txt \
        /bandersnatch/[resolver] \
     ; fi

CMD ["python", "/bandersnatch/src/runner.py", "3600"]

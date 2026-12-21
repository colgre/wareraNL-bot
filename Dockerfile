# The website's fast build solver (rijksoverheid_web/app/services/builder_engine) is a small
# C++ library. It is compiled in its own stage, so the final image carries no compiler and
# this step only reruns when engine.cpp changes.
FROM python:3.12.9-slim-bookworm AS builder-engine
RUN apt-get update && apt-get install -y --no-install-recommends g++ && rm -rf /var/lib/apt/lists/*
COPY rijksoverheid_web/app/services/builder_engine/engine.cpp /src/engine.cpp
RUN g++ -O2 -std=c++17 -shared -fPIC -pthread -static-libstdc++ -static-libgcc \
        -o /src/libbuilder_engine.so /src/engine.cpp

FROM python:3.12.9-slim-bookworm

WORKDIR /bot

# Install dependencies first (cached layer)
COPY pyproject.toml .
RUN pip install --no-cache-dir ".[website]"

COPY . .
COPY --from=builder-engine /src/libbuilder_engine.so /bot/rijksoverheid_web/app/services/builder_engine/libbuilder_engine.so

# CMD instead of ENTRYPOINT so docker-compose can override per service
CMD ["python", "bot.py"]

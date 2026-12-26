FROM rust:1-bookworm AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock build.rs ./
COPY graphql graphql
COPY src src
COPY benches benches
COPY bot/bridge bot/bridge
RUN cargo build --locked --release --manifest-path bot/bridge/Cargo.toml --target-dir target

FROM python:3.12-slim-bookworm
WORKDIR /app
COPY bot/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --create-home vexel && mkdir /data && chown vexel /data
COPY --from=build /src/target/release/vexel-bridge .runtime/vexel-bridge
COPY bot/vexel vexel
COPY bot/tests tests
ENV VEXEL_HOME=/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER vexel
RUN python -m unittest discover -s tests
ENTRYPOINT ["python","-m","vexel"]
CMD ["run"]

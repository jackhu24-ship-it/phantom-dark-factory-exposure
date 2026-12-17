# Building and Running the FastAPI Service

## Build the Docker image

```bash
docker build -t fastapi-sqlite-service .
```

## Run the container

```bash
docker run -d -p 8000:8000 -e PORT=8000 --name fastapi-sqlite-service fastapi-sqlite-service
```

- The service will be accessible at `http://localhost:8000`.
- The `PORT` environment variable can be changed to run the service on a different port.
- The SQLite database will be stored in the `/data` directory inside the container. If you need persistence across restarts, mount a volume:

```bash
docker run -d -p 8000:8000 -e PORT=8000 -v /path/on/host:/data --name fastapi-sqlite-service fastapi-sqlite-service

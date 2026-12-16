# One image, three places: local Docker, AWS Lambda (via Lambda Web Adapter), or any container service.
FROM --platform=linux/amd64 public.ecr.aws/docker/library/python:3.12-slim

# AWS Lambda Web Adapter: lets this normal HTTP server run on Lambda. Inactive outside Lambda.
COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:1.0.0 /lambda-adapter /opt/extensions/lambda-adapter

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src \
    PORT=8000 AWS_LWA_PORT=8000 AWS_LWA_READINESS_CHECK_PATH=/health
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt boto3

COPY src ./src
COPY data/companies_*.csv ./data/

RUN useradd --create-home appuser && chown -R appuser /app
USER appuser

EXPOSE 8000
CMD ["python", "-m", "jobhunt.server", "--transport", "http"]

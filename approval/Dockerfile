FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1
RUN useradd --system approval
WORKDIR /app
COPY pyproject.toml .
COPY src src
RUN pip install --no-cache-dir --root-user-action=ignore .
USER approval
EXPOSE 8080
CMD ["python", "-m", "approval"]

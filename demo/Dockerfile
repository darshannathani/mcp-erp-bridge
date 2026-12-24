FROM python:3.13.18-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f
ENV PYTHONUNBUFFERED=1
RUN useradd --system demo
WORKDIR /app
COPY constraints.txt .
RUN pip install --no-cache-dir --root-user-action=ignore -c constraints.txt httpx
COPY demo.py .
USER demo
ENTRYPOINT ["python", "demo.py"]

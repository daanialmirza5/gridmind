FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends gcc && rm -rf /var/lib/apt/lists/*

COPY requirements.txt requirements-gemini.txt ./
RUN pip install --no-cache-dir -r requirements-gemini.txt

COPY . .
RUN chmod +x entrypoint.sh

ENV DATABASE_URL=sqlite:////app/data/gridmind.db
EXPOSE 8000

CMD ["./entrypoint.sh"]

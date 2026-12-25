FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV ENV=production
ENV MONITOR_HOST=0.0.0.0

EXPOSE 5055

# Needs MONITOR_USER and MONITOR_PASSWORD at run time; the container exits without them.
CMD ["python", "monitor.py", "--serve"]

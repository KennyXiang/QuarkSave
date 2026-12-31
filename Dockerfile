FROM python:3.13-alpine@sha256:9ef1a599f863231c3d91e941389bfdc4a2d6070557243d54df1a4e57015b960e
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY lite /app/lite
COPY LICENSE /app/LICENSE
RUN apk add --no-cache tzdata && chmod -R a+rX /app/lite && chmod a+r /app/LICENSE
USER 1000:1000
EXPOSE 5005
CMD ["python", "-m", "lite"]

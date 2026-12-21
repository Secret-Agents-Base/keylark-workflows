# The workflow's own test app. The manifest goes to /keylark/manifest.json, where the platform reads it.
FROM public.ecr.aws/docker/library/node:22-alpine@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a
ARG SLUG=hello
ARG APP_DISPLAY=embedded
WORKDIR /app
COPY server.js ./
COPY keylark/manifest.json /keylark/manifest.json
USER node
ENV PORT=8080
EXPOSE 8080
CMD ["node", "server.js"]

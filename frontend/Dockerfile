# Builds the static bundle; at run time copies it into the volume served by Caddy, then exits.
FROM node:20-alpine AS build
WORKDIR /src
COPY package.json package-lock.json* ./
RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi
COPY . .
ENV VITE_API_BASE=/api
RUN npm run build

FROM alpine:3.20
COPY --from=build /src/dist /dist
CMD ["sh", "-c", "rm -rf /out/* && cp -r /dist/. /out/ && echo 'frontend bundle published'"]

FROM golang:1.25-alpine AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY cmd/ ./cmd/
RUN CGO_ENABLED=0 go build -trimpath -o /out/core ./cmd/core

FROM alpine:3.22
RUN apk add --no-cache ca-certificates
COPY --from=build /out/core /usr/local/bin/core
USER 65534:65534
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/core"]

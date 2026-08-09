#!/bin/bash
# Minimal HTTP client built on bash's /dev/tcp.
#
# The pinned reth and Lighthouse images are plain ubuntu with no curl and no
# wget, so container healthchecks cannot shell out to an HTTP client. bash is
# present in both, and `/dev/tcp` is a bash builtin, so this file gives the
# healthchecks a dependency-free way to make a real request (not just a TCP
# connect, which would report "healthy" before the RPC server is listening on
# the right handler).
#
# Sourced by the scripts in this directory; not meant to be run directly.

# http_get <host> <port> <path> -> full response (headers + body) on stdout
http_get() {
  local host="$1" port="$2" path="$3"
  exec 3<>"/dev/tcp/${host}/${port}" || return 1
  printf 'GET %s HTTP/1.1\r\nHost: %s\r\nAccept: application/json\r\nUser-Agent: devnet-healthcheck\r\nConnection: close\r\n\r\n' \
    "${path}" "${host}" >&3 || return 1
  timeout 4 cat <&3
  local rc=$?
  exec 3<&- 2>/dev/null || true
  return ${rc}
}

# http_post_json <host> <port> <path> <json-body> -> full response on stdout
http_post_json() {
  local host="$1" port="$2" path="$3" body="$4"
  exec 3<>"/dev/tcp/${host}/${port}" || return 1
  printf 'POST %s HTTP/1.1\r\nHost: %s\r\nContent-Type: application/json\r\nUser-Agent: devnet-healthcheck\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s' \
    "${path}" "${host}" "${#body}" "${body}" >&3 || return 1
  timeout 4 cat <&3
  local rc=$?
  exec 3<&- 2>/dev/null || true
  return ${rc}
}

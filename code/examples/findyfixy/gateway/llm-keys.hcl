# The gateway's key writer: OpenBao Agent renders each hosted provider's API key into memory-only
# storage that the gateway mounts read-only (docker-compose.yml, service llm-keys).
#
#   OpenBao kv/data/llm/<provider> ──(read-only pass)──► llm-keys ──► /run/llm-keys/<provider> (tmpfs)
#                                                                        └─► gateway: apiKey: {file: ...}
#
# The gateway reads a key file at start and reloads when it changes, so a key entered with
# `make llm-key` reaches it within the render interval, with no restart. A key never sits on the
# host's disk or in an environment variable. An empty file means no key was entered yet.

vault {
  address = "http://openbao:8200"
}

auto_auth {
  method "token_file" {
    config = {
      token_file_path = "/run/bao/llm-keys/token"
    }
  }
}

template_config {
  static_secret_render_interval = "1m"
  exit_on_retry_failure         = true
}

template {
  contents    = "{{ with secret \"kv/data/llm/anthropic\" }}{{ .Data.data.api_key }}{{ end }}"
  destination = "/run/llm-keys/anthropic"
  perms       = "0444"
}

template {
  contents    = "{{ with secret \"kv/data/llm/openai\" }}{{ .Data.data.api_key }}{{ end }}"
  destination = "/run/llm-keys/openai"
  perms       = "0444"
}

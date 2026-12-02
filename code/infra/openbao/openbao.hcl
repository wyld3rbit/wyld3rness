# OpenBao: a real server, not dev mode, so no key is ever printed.
#
# Storage is OpenBao's integrated storage (Raft) as a single node, on the named
# volume `baodata` (docker-compose.yml): a restart of the container, the VM or the
# machine keeps the signing key and every secret, and starts sealed. `make up`
# unseals it through the API (src/wyld3rness/vault.py) with the key kept in
# .bao/unseal.key. Production runs three or five nodes and unseals from a key
# service. OpenBao 2 has no plain file storage; Raft is its one persistent backend
# that needs no other service.
storage "raft" {
  path    = "/openbao/file"
  node_id = "openbao"
}

listener "tcp" {
  address     = "0.0.0.0:8200"
  tls_disable = true  # reachable only on 127.0.0.1 and the internal wyld3rness network
}

disable_mlock = true  # the container has no capabilities (docker-compose.yml)
ui            = true  # the web UI at http://127.0.0.1:8200/ui, to inspect the key, policies and passes
api_addr      = "http://127.0.0.1:8200"
cluster_addr  = "http://127.0.0.1:8201"  # Raft requires one; a single node never dials it

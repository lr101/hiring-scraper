variable "REGISTRY_CACHE_REPO" {
  default = ""
}

group "default" {
  targets = ["quality", "app", "db"]
}

target "runtime-base" {
  context = "."
  dockerfile = "Dockerfile"
  target = "runtime-base"
  cache-from = compact([
    "type=gha,scope=hiring-scraper-runtime-base",
    REGISTRY_CACHE_REPO != "" ? "type=registry,ref=ghcr.io/${REGISTRY_CACHE_REPO}/hiring-scraper:buildcache-runtime-base" : ""
  ])
  cache-to = ["type=gha,mode=max,scope=hiring-scraper-runtime-base,ignore-error=true,timeout=2m"]
}

target "quality" {
  tags = ["hiring-scraper-checks:ci"]
  cache-from = compact([
    "type=gha,scope=hiring-scraper-checks",
    REGISTRY_CACHE_REPO != "" ? "type=registry,ref=ghcr.io/${REGISTRY_CACHE_REPO}/hiring-scraper:buildcache-checks" : ""
  ])
  cache-to = ["type=gha,mode=max,scope=hiring-scraper-checks,ignore-error=true,timeout=2m"]
}

target "app" {
  tags = ["hiring-scraper:ci"]
  cache-from = compact([
    "type=gha,scope=hiring-scraper-app",
    "type=gha,scope=hiring-scraper-runtime-base",
    REGISTRY_CACHE_REPO != "" ? "type=registry,ref=ghcr.io/${REGISTRY_CACHE_REPO}/hiring-scraper:buildcache-app" : "",
    REGISTRY_CACHE_REPO != "" ? "type=registry,ref=ghcr.io/${REGISTRY_CACHE_REPO}/hiring-scraper:buildcache-runtime-base" : ""
  ])
  cache-to = ["type=gha,mode=max,scope=hiring-scraper-app,ignore-error=true,timeout=2m"]
}

target "db" {
  tags = ["hiring-scraper-postgis-pgvector:ci"]
  cache-from = compact([
    "type=gha,scope=hiring-scraper-db",
    REGISTRY_CACHE_REPO != "" ? "type=registry,ref=ghcr.io/${REGISTRY_CACHE_REPO}/hiring-scraper:buildcache-db" : ""
  ])
  cache-to = ["type=gha,mode=max,scope=hiring-scraper-db,ignore-error=true,timeout=2m"]
}

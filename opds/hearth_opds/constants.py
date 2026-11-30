"""Protocol identifiers shared by the OPDS feed, PSE and progression code."""

ATOM_NS = "http://www.w3.org/2005/Atom"
OPDS_NS = "http://opds-spec.org/2010/catalog"
DCTERMS_NS = "http://purl.org/dc/terms/"
OPENSEARCH_NS = "http://a9.com/-/spec/opensearch/1.1/"
PSE_NS = "http://vaemendis.net/opds-pse/ns"

PSE_REL = "http://vaemendis.net/opds-pse/stream"
PROGRESSION_REL = "http://opds-spec.org/progression"
AUTH_DOC_REL = "http://opds-spec.org/auth/document"

ATOM_FEED_MEDIA_TYPE = "application/atom+xml;profile=opds-catalog;kind=acquisition"
ATOM_NAV_MEDIA_TYPE = "application/atom+xml;profile=opds-catalog;kind=navigation"
OPENSEARCH_MEDIA_TYPE = "application/opensearchdescription+xml"
PROGRESSION_MEDIA_TYPE = "application/opds-progression+json"
AUTH_DOC_MEDIA_TYPE = "application/opds-authentication+json"
PROBLEM_MEDIA_TYPE = "application/problem+json"

ERROR_REGISTRY = "https://registry.opds.io/error#"
BASIC_AUTH_TYPE = "http://opds-spec.org/auth/basic"

CATALOG_PATH = "/opds"
OPTIMIZED_CATALOG_PATH = "/opds/optimized"
OPTIMIZED_DOWNLOAD_PATH = "/opds/optimized/download/"
EPUB_MEDIA_TYPE = "application/epub+zip"
OPTIMIZED_LINK_TITLE = "Optimized EPUB (downscaled images)"
OPTIMIZED_CACHE_VERSION = "v1"

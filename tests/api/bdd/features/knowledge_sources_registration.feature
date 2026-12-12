Feature: Knowledge Source registration and tool pinning
  As an organization administrator
  I want to register read-only external MCP Knowledge Sources and pin approved tools
  So that members can query approved enterprise knowledge safely

  Scenario: Org Admin registers a Knowledge Source with pinned read-only tools
    Given I am signed in as an owner of company "acme-hk"
    And an external HTTPS MCP server at "https://kb.acme.example/mcp" exposes tools "search_docs" and "delete_doc"
    When I discover the endpoint and create a Knowledge Source with slug "acme-kb" pinning only "search_docs"
    Then the Knowledge Source "acme-kb" is saved with status "active"
    And tool "search_docs" is pinned with its canonical SHA-256 schema hash
    And tool "delete_doc" is not registered and never exposed to the agent

  Scenario: Non-admin member cannot register or modify a Knowledge Source
    Given I am signed in as a regular member of company "acme-hk"
    When I send a request to create a Knowledge Source for company "acme-hk"
    Then the API responds with 403 Forbidden

  Scenario: Org-shared Token requires explicit confirmation
    Given I am signed in as an owner of company "acme-hk"
    When I create a Knowledge Source with auth_mode "org_shared_token" and confirm_shared_scope false
    Then the API responds with 400 Bad Request
    And no Knowledge Source is created

  Scenario: Non-HTTPS and stdio transports are rejected
    Given I am signed in as an owner of company "acme-hk"
    When I create a Knowledge Source with endpoint_url "http://kb.acme.example/mcp"
    Then the request is rejected because endpoints must use https://
    When I attempt to register a local stdio command as a Knowledge Source
    Then the request is rejected because stdio transport is not supported

  Scenario: Cloud Deployment Mode blocks private and metadata IP endpoints
    Given the installation runs in Deployment Mode "cloud"
    And I am signed in as an owner of company "acme-hk"
    When I probe a Knowledge Source URL resolving to "169.254.169.254" or "10.0.0.12"
    Then the request is rejected with an SSRF error before any outbound HTTP call is made

  Scenario: On-premises Deployment Mode allows explicitly allowlisted private hosts
    Given the installation runs in Deployment Mode "onprem"
    And "rag.corp.internal" is in the private host allowlist
    And "other.corp.internal" is not in the private host allowlist
    And I am signed in as an owner of company "acme-hk"
    When I probe "https://rag.corp.internal/mcp"
    Then the probe succeeds
    When I probe "https://other.corp.internal/mcp"
    Then the request is rejected with an SSRF error

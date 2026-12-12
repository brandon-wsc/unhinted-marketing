Feature: Per-user Knowledge Grant (OAuth 2.1 PKCE)
  As an organization member
  I want Unhinted to query external Knowledge Sources using my own identity
  So that my enterprise RAG/ontology enforces my personal access rights

  Scenario: Member connects a Knowledge Grant via OAuth 2.1 PKCE
    Given company "acme-hk" has an active Knowledge Source "acme-kb" with auth_mode "user_oauth"
    And I am signed in as member "alice@acme.example"
    When I start OAuth for "acme-kb" and complete the provider callback with a valid code and state
    Then an encrypted Knowledge Grant is stored for "acme-kb" and "alice@acme.example" with status "active"
    And the raw access token is never returned in API responses

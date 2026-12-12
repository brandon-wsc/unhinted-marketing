Feature: Anti-rug-pull schema-hash pinning
  As an organization administrator
  I want tool schema or description changes on external MCP servers to fail closed
  So that a compromised or mutated server cannot inject instructions or alter behavior silently

  Scenario: Org Admin re-approves drifted tool to restore queries
    Given I am signed in as an owner of company "acme-hk"
    And tool "search_docs" on "acme-kb" is "drift_suspended"
    When an Org Admin inspects the updated schema and calls reapprove-tools
    Then "search_docs" is updated with the new hash and status "approved"
    And source "acme-kb" is restored to status "active"

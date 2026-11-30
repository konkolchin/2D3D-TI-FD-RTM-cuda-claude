"""Deterministic failure classification.

  run            -- the rule engine: load_rules(pack), classify(case, rules),
                    classify_test_run(doc, rules); CLI over one case or test run
  pytest_output  -- pytest terminal output -> a test_run.v1 document
  packs/         -- one rule table per runner kind: "gtest", "pytest", "build"
"""

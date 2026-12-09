-- TODO(customer): replace the identity and source object names; run as the Entra SQL administrator.
-- Grant SELECT only on this approved projection; do not grant db_datareader.
CREATE USER [logic-app-csr-reader] FROM EXTERNAL PROVIDER;
GRANT SELECT ON OBJECT::[triage].[CsrIntake] TO [logic-app-csr-reader];

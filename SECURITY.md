# Security and privacy
This is an experimental, unofficial, single-household read-only integration. Run it only for accounts you are authorised to access, with bank-enforced view-only permissions and normal MFA. Do not expose the upstream service directly to the internet. Keep the container and Chromium updated.
 
Report potential vulnerabilities privately using GitHub private vulnerability reporting when enabled. Otherwise do not disclose exploit details or sensitive records in a public issue; request a private reporting channel first.
 
Bank access numbers and passwords belong in runtime secrets or environment variables, never chat, source, image layers, tool arguments or logs. The independent MCP token grants access to financial information. Protect local database volumes and backups; MCP responses may contain sensitive data. Never upload raw transaction records or browser captures to issues or CI.
 
If a secret is accidentally committed, revoke/rotate it promptly and investigate exposure. Removing a file from the latest commit does not erase history or distributed copies.

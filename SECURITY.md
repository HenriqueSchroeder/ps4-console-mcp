# Security

Please report vulnerabilities through GitHub's *Report a vulnerability* button (Security tab), not
in a public issue.

In scope: anything that lets the console, the network or another local user run code on the
computer, read the pairing keys, or make the server read or write files outside what the README
describes. GoldHEN's FTP and klog, and the debugger that
`debug_load` puts on the console, have no authentication or encryption: use them only on a network
you trust.

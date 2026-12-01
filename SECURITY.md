# Security

Please report security problems privately. Don't open a public issue. On GitHub, use
**Security → Report a vulnerability** on this repository. You'll get a reply within a
week.

## What Glowbo protects

- **Your PC only, by default.** Glowbo listens only on your own PC.
- **Other devices.** Phones and other computers can use Glowbo only if you turn on
  **Settings → Other devices**. Even then:
  - it listens only on your home network and Tailscale addresses, never the internet;
  - each device needs the access code;
  - a new code signs every device out.
- **Websites.** Websites you visit can't control Glowbo through your browser. Glowbo
  refuses requests that other websites start, and requests sent under a name it doesn't
  recognise (DNS rebinding).

## Known limits

- **Plain HTTP on your home network.** Other devices on your Wi-Fi use plain HTTP, not
  HTTPS. Tailscale traffic is encrypted, and `tailscale serve` adds HTTPS.
- **Plaintext tokens.** Light tokens (Home Assistant, Nanoleaf, Hue Bridge) are stored in
  plain text in `%APPDATA%\Glowbo\config.json`, readable by your Windows account.
- **Unsigned releases.** Releases aren't code-signed yet. Each release lists the zip's
  SHA-256, so you can check your download.

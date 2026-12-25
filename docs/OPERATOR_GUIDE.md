# Zion operator guide

From a blank card to a device that reports to Zion-HQ, for the production image on a KV260 or KR260.

> The steps were checked in the Xilinx emulator, not yet on a physical board. Start with **one** board, and note anything that differs.

## You need

- The board, its power supply, a network cable and a microSD card of 32 GB or more
- A USB cable for the serial console
- The image folder `zion-image-production` for **your** board
- For HQ: its address, its `ca.crt` when it uses a private CA, and permission to add devices

## 1. Flash the card

This erases the whole card. Find its name first, and check size and model:

```bash
lsblk -d -o NAME,SIZE,MODEL
```

Then, in the image folder, with the right name in place of `sdX`:

```bash
sudo ./flash-sdcard.sh /dev/sdX
```

Cards with an older Zion image (four partitions, no `/pst`) must be flashed again. They cannot be updated.

## 2. First start

1. Insert the card, connect the network and the serial console (115200 8N1), and switch on.
2. Wait about two minutes. The console then shows the address of the device and a **setup code**.
3. Open `https://<address>:8443`. The browser warns about the certificate, because the device made it itself.
4. Enter the setup code, a user name and a password of at least 8 characters.

The code works once. After five wrong codes there is a pause of 60 seconds. The production image has no shell login and no default password.

## 3. Set up the device

| To do | Page |
|---|---|
| Address, DNS, Wi-Fi | **Network** → Wired, Wireless |
| Time zone and time servers | **Time** → Clock |
| More users | **Access & Security** → Users |
| SSH, with keys only, off by default | **Access & Security** → SSH |
| Firewall | **Access & Security** → Firewall |

A network change is on trial until you confirm it. If you lose the connection and cannot confirm, the device goes back to the earlier settings by itself.

## 4. Pair with HQ

1. In HQ, open **Devices** → **Add device** and copy the **pairing token**. It is shown once and is valid for 15 minutes.
2. On the device, open **Network** → **HQ**.
3. Enter the HQ address and the token. Paste `ca.crt` under **CA certificate** when HQ uses a private CA.
4. Choose **Pair with HQ**. The device shows as online in HQ within a minute.

If pairing fails, create a new token: a token that was used, even when its answer was lost, does not work again. Without a connection the device keeps working and sends its reports later. HQ shows it as offline after about a minute.

## 5. Update

**One device:** open **Updates & Backup** → **Update**, choose the `.swu` file, install it, then reboot when asked.

**From HQ:** open **Updates** → **Artifacts** and upload the `.swu` with its version and the SHA-256 from the build. When it is verified, start it under **Rollouts**, best with a small first stage such as `canary, 25%, 100%`.

- The new system is written beside the running one, so an update that stops halfway changes nothing.
- After the reboot, leave the device on. It confirms the new system after 60 healthy seconds. If the new system fails, the device returns to the old one, after about five minutes.
- Settings, accounts and the pairing are kept.
- Packages with another key, for another board or with a lower version are refused.

## 6. Backup and reset

- **Updates & Backup** → **Backup & restore** exports a backup. It can only be restored on the same device.
- **System** → **Power & reset** has two resets:

| Reset | Erases | Keeps |
|---|---|---|
| System reset | Settings, logs, history | Accounts, pairing, backups |
| Factory reset | Also accounts, pairing and backups | Identity of the device |

After a factory reset the console shows a new setup code.

## When something is wrong

| What you see | What to do |
|---|---|
| No setup code on the console | An administrator already exists. Otherwise restart the device |
| The page does not open | Use `https` and port 8443. Read the address on the console again |
| The page says the device is starting | Wait up to three minutes after switching on |
| Every administrator password is lost | Factory reset from HQ if the device is paired, otherwise flash the card again |
| HQ is not reached | Port 50051 for reports and 9443 for files must be open from the device to HQ |
| The update page is slow during an install | Wait; the install goes on |
| Anything else | **Updates & Backup** → **Update** → **Diagnostics** gives a file for support |

## Never ship

- `zion-image-ivv` or a domain image: they have the login `zion` / `zion`
- An image made without `make release`: its parts and its signature are not guaranteed

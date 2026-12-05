---
icon: lucide/circle-arrow-up
description: >-
  Upgrade Colcon Dashboard with apt, pipx, or pip, and make sure that the
  server runs the new version.
---

# Upgrade

Each way to install the dashboard has its own upgrade command. Use the command for the install that you have.

## Find your install and your version

The dashboard tells you when a newer version exists:

- The workspace picker shows a note with the new version and the upgrade command for your install.
- **About** in the settings (the gear button) shows your version, the newest version, and the same command. The deb package asks apt for the newest version, and other installs ask PyPI. Click **Check now** to ask at once.

In a terminal, `colcon-dashboard --version` prints the installed version.

## Run the upgrade

=== "Ubuntu PPA"

    ```bash
    sudo apt update
    sudo apt install --only-upgrade python3-colcon-dashboard
    ```

    The package also upgrades with the usual system updates (`sudo apt upgrade`).

    A new release reaches the PPA later than PyPI, because Launchpad builds the packages first. This usually takes about one hour. To see the version that apt can install, read the `Candidate` line:

    ```bash
    sudo apt update
    apt policy python3-colcon-dashboard
    ```

=== "pipx"

    ```bash
    pipx upgrade colcon-dashboard
    ```

=== "pip"

    Use the pip of the virtual environment that has the dashboard:

    ```bash
    ~/.venvs/colcon-dashboard/bin/pip install --upgrade colcon-dashboard
    ```

=== "From a checkout"

    Pull, and install again:

    ```bash
    git -C colcon-dashboard pull
    pipx install --force ./colcon-dashboard
    ```

## After the upgrade

An upgrade replaces the files of the dashboard, but the running server keeps the old code. The server restarts by itself when no build runs, usually within a minute, and the open pages reload (see [restart after an upgrade](configuration.md#restart-after-an-upgrade)). Until then, the note in the workspace picker offers a button that restarts the server at once.

Version 0.11.1 and older do not restart by themselves. After an upgrade from one of them, run this command once:

```bash
colcon-dashboard --restart-service
```

To make sure that the server runs the new version, read the version in **About**. If it still shows the old version, see [an upgrade does not show](troubleshooting.md#the-service-does-not-start-or-an-upgrade-does-not-show).

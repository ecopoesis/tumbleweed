# The kiosk VM image (S27, DECISIONS D33 (6)): a GPT disk image with an EFI system partition (a
# UKI under systemd-boot) and a btrfs root, made by systemd-repart, for QEMU (UTM) on x86_64 and
# aarch64. An appliance image: it boots the system it was built from and is not rebuilt in place.
{ self }:
{
  config,
  lib,
  pkgs,
  modulesPath,
  ...
}:
{
  imports = [
    self.nixosModules.default
    "${modulesPath}/image/repart.nix"
    # virtio disk, network, GPU and input: UTM and QEMU
    "${modulesPath}/profiles/qemu-guest.nix"
  ];

  system.stateVersion = "26.05";
  networking.hostName = "tumbleweed";

  services.tumbleweed = {
    enable = true;
    kiosk.enable = true;
    # The root file system holds /home (no separate disk in an image).
    btrfs.filesystem = "/";
  };

  # The loader is installed into the image by hand (below): a UKI under the EFI default path.
  boot.loader.grub.enable = false;

  # The first-boot prompt is on the console, and systemd's status lines would scroll it away.
  boot.kernelParams = [ "systemd.show_status=false" ];

  # The disk is grown by resizing the image file (README) and rebooting: the partition and the
  # file system follow at boot. There is no administrator account in the image on purpose (no
  # wheel, root locked), so nobody could do it by hand (D33 (6)).
  boot.growPartition = true;

  fileSystems = {
    "/" = {
      device = "/dev/disk/by-partlabel/root";
      fsType = "btrfs";
      autoResize = true;
      options = [
        "compress=zstd"
        "noatime"
      ];
    };
    "/boot" = {
      device = "/dev/disk/by-partlabel/esp";
      fsType = "vfat";
    };
  };

  system.image = {
    id = "tumbleweed";
    version = "0.0.0";
  };

  image.repart = {
    enable = true;
    name = "tumbleweed-kiosk";
    # OVMF does not work with repart's default sector size of 4096.
    sectorSize = 512;
    partitions = {
      esp = {
        contents =
          let
            efiArch = config.nixpkgs.hostPlatform.efiArch;
          in
          {
            "/EFI/BOOT/BOOT${lib.toUpper efiArch}.EFI".source =
              "${config.systemd.package}/lib/systemd/boot/efi/systemd-boot${efiArch}.efi";
            "/EFI/Linux/${config.system.boot.loader.ukiFile}".source =
              "${config.system.build.uki}/${config.system.boot.loader.ukiFile}";
          };
        repartConfig = {
          Type = "esp";
          Format = "vfat";
          Label = "esp";
          SizeMinBytes = if config.nixpkgs.hostPlatform.isx86_64 then "128M" else "160M";
        };
      };
      root = {
        storePaths = [ config.system.build.toplevel ];
        repartConfig = {
          Type = "root";
          Format = "btrfs";
          Label = "root";
          # Room for the user's files and snapshots; the image is sparse, and the disk can be
          # grown afterwards (README).
          SizeMinBytes = "20G";
        };
      };
    };
  };
}

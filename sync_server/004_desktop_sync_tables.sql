-- KhataShop desktop app: two new tables for the desktop sync service.
-- Safe to run more than once. It only creates these two tables and changes nothing else.
--
--   ks_desktop_device   one row per desktop computer signed in (token is stored only as a hash)
--   ks_desktop_bill     which offline bill (by its id on the computer) became which real bill,
--                       so a bill is never saved twice even if the internet drops mid-sync
--
-- To sign a computer out from the server:
--   UPDATE ks_desktop_device SET active = 0 WHERE id = <id>;
-- To see the computers:
--   SELECT id, company_detail_id, user_id, name, active, created, last_seen FROM ks_desktop_device;

SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS `ks_desktop_device` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `company_detail_id` int(11) NOT NULL,
  `user_id` int(11) NOT NULL,
  `name` varchar(100) NOT NULL,
  `token_hash` char(64) NOT NULL,
  `active` tinyint(1) NOT NULL DEFAULT 1,
  `created` datetime NOT NULL,
  `last_seen` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_ks_desktop_device_token` (`token_hash`),
  KEY `idx_ks_desktop_device_company` (`company_detail_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

CREATE TABLE IF NOT EXISTS `ks_desktop_bill` (
  `uuid` char(36) NOT NULL,
  `device_id` int(11) NOT NULL,
  `company_detail_id` int(11) NOT NULL,
  `bill_id` int(11) NOT NULL,
  `bill_no` varchar(30) NOT NULL,
  `offline_no` varchar(30) NOT NULL DEFAULT '',
  `offline_created` datetime NOT NULL,
  `synced` datetime NOT NULL,
  PRIMARY KEY (`uuid`),
  KEY `idx_ks_desktop_bill_bill` (`bill_id`),
  KEY `idx_ks_desktop_bill_company` (`company_detail_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

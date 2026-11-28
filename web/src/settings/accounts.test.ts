// «Вид» of an account: a kind's providers each a choice of their own, then the kind with
// one's own server; a saved account is shown as the provider whose settings it has.
import { describe, expect, it } from "vitest";

import type { AccountKindSpec } from "@/api/types";
import { choices, presetOf } from "@/settings/Accounts";

const mail: AccountKindSpec = {
  title: "Почта IMAP/SMTP",
  fields: [],
  secret_title: "Пароль приложения",
  presets: { gmail: { imap_host: "imap.gmail.com", imap_port: 993 }, yandex: { imap_host: "imap.yandex.ru", imap_port: 993 } },
  preset_titles: { gmail: "Почта Gmail" },
};
const token: AccountKindSpec = { title: "Сервис", fields: [], secret_title: "Токен", presets: {}, preset_titles: {} };

describe("account kinds", () => {
  it("lists each provider, then one's own server", () => {
    expect(choices({ imap_smtp: mail, demo: token }).map((c) => c.title)).toEqual([
      "Почта Gmail",
      "Почта IMAP/SMTP: yandex",
      "Почта IMAP/SMTP — свой сервер",
      "Сервис",
    ]);
  });

  it("knows the provider a saved account was made with", () => {
    expect(presetOf(mail, { email: "a@gmail.com", imap_host: "imap.gmail.com", imap_port: 993 })).toBe("gmail");
    expect(presetOf(mail, { imap_host: "mail.company.local", imap_port: 993 })).toBe("");
  });
});

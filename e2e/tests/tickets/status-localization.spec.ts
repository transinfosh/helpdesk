import { expect, test, uid, usePersona } from "../../helpers/fixtures";
import { resetDefaultTicketView } from "../../helpers/list";
import { personas } from "../../helpers/personas";

usePersona("agent");

test("translated status labels still filter and save the English keys", async ({
  page,
  api,
  apiAs,
}) => {
  const user = personas.agent.email;
  await resetDefaultTicketView(api, user);
  const { language } = await api.get("User", user);
  const customer = await apiAs("customer");
  const subject = `Localized status ${uid()}`;
  const ticket = await customer.call("helpdesk.helpdesk.doctype.hd_ticket.api.new", {
    doc: { subject, description: "<p>Testing translated status labels.</p>" },
  });
  const detail = `/helpdesk/tickets/${ticket.name}`;
  try {
    await api.update("User", user, { language: "en" });
    await page.goto(detail);
    const header = page.getByRole("banner");
    await expect(header.getByRole("button", { name: "Open", exact: true })).toBeVisible();

    await api.update("User", user, { language: "zh" });
    await page.reload();
    await header.getByRole("button", { name: "待处理", exact: true }).click();
    await page.getByRole("menuitem", { name: "已解决", exact: true }).click();
    await expect.poll(async () => (await api.get("HD Ticket", ticket.name)).status)
      .toBe("Resolved");

    await page.goto("/helpdesk/tickets");
    await page.getByRole("button", { name: "筛选", exact: true }).click();
    const filter = page.getByRole("dialog", { name: "筛选" });
    await filter.getByPlaceholder("添加筛选器...").fill("状态");
    await filter.getByRole("option", { name: "状态", exact: true }).click();
    await filter.getByPlaceholder("搜索...").fill("已解决");
    const filtered = page.waitForResponse((response) =>
      response.url().includes("get_list_data") &&
      (response.request().postData() || "").includes("Resolved")
    );
    await filter.getByRole("option", { name: "已解决", exact: true }).click();
    expect((await filtered).ok()).toBeTruthy();
    await expect(filter).toContainText("已解决");
  } finally {
    await api.update("User", user, { language });
    await resetDefaultTicketView(api, user);
  }
});

test("the activity email displays content taller than 500px without an inner scrollbar", async ({
  page,
  apiAs,
}) => {
  const customer = await apiAs("customer");
  const ticket = await customer.call("helpdesk.helpdesk.doctype.hd_ticket.api.new", {
    doc: {
      subject: `Tall email ${uid()}`,
      description: Array.from({ length: 30 }, (_, i) => `<p>Line ${i + 1}</p>`).join(""),
    },
  });

  await page.goto(`/helpdesk/tickets/${ticket.name}`);
  const frame = page.locator('iframe[title="Email content"]:visible').last();
  await expect.poll(() => frame.evaluate((element: HTMLIFrameElement) => {
    const height = element.clientHeight;
    const contentHeight = element.contentDocument?.scrollingElement?.scrollHeight ?? 0;
    return height > 500 && contentHeight > 500 && height >= contentHeight;
  })).toBe(true);
});

test("the customer sees the translated customer-specific status", async ({
  api,
  pageAs,
  ticket,
}) => {
  const user = personas.customer.email;
  const { language } = await api.get("User", user);
  const customer = await pageAs("customer");
  await api.update("HD Ticket", ticket.name, { status: "Replied" });
  try {
    await api.update("User", user, { language: "en" });
    await customer.goto(`/help/tickets/${ticket.name}`);
    await expect(customer.getByText("Awaiting Response", { exact: true }).first()).toBeVisible();
    await api.update("User", user, { language: "zh" });
    await customer.reload();
    await expect(customer.getByText("等待回复", { exact: true }).first()).toBeVisible();
  } finally {
    await api.update("User", user, { language });
  }
});

import type { Route } from "@playwright/test";
import type { Api } from "../../helpers/api";
import { expect, test, uid, usePersona } from "../../helpers/fixtures";
import { personas } from "../../helpers/personas";
import { openTicket, runTicketMethod } from "../../helpers/ticket";

usePersona("agent");

const languages = new Map<string, string>();
test.beforeEach(async ({ api }) => {
  for (const user of [personas.agent.email, personas.customer.email]) {
    const { language } = await api.get("User", user);
    languages.set(user, language);
    await api.update("User", user, { language: "en" });
  }
});
test.afterEach(async ({ api }) => {
  for (const [user, language] of languages)
    await api.update("User", user, { language });
  languages.clear();
});

async function addImage(api: Api, ticket: string, color: string) {
  const name = `preview-${uid()}.svg`;
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="1600" height="900">
    <title>${name}</title><rect width="1600" height="900" fill="${color}"/>
  </svg>`;
  return api.insert("File", {
    file_name: name,
    content: Buffer.from(svg).toString("base64"),
    decode: 1,
    is_private: 1,
    attached_to_doctype: "HD Ticket",
    attached_to_name: ticket,
  });
}

async function addEmail(api: Api, agent: Api, ticket: string) {
  const first = await addImage(api, ticket, "navy");
  const second = await addImage(api, ticket, "green");
  await runTicketMethod(agent, ticket, "reply_via_agent", {
    message: `<p><img src="${first.file_url}" alt="First screenshot"></p>
      <p><img src="${second.file_url}" alt="Second screenshot"></p>`,
  });
  return first;
}

test("agent email images support keyboard navigation, pointer zoom, and safe panning", async ({
  page,
  api,
  apiAs,
  ticket,
}) => {
  await addEmail(api, await apiAs("agent"), ticket.name);
  await openTicket(page, ticket.name);

  const source = page
    .frameLocator(
      'iframe[title="Email content"][srcdoc*="First screenshot"]:visible'
    )
    .getByRole("button", { name: "First screenshot" });
  await source.dblclick();
  const dialog = page.getByRole("dialog", { name: "Image preview" });
  await expect(dialog).toHaveCSS("color-scheme", "dark");
  const close = dialog.getByRole("button", { name: "Close" });
  await expect(close).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(
    dialog.getByRole("button", { name: "Previous image" })
  ).toBeFocused();
  await page.keyboard.press("Shift+Tab");
  await expect(close).toBeFocused();

  await page.keyboard.press("ArrowRight");
  await expect(dialog.getByText("2 / 2")).toBeVisible();
  await expect(
    dialog.getByRole("img", { name: "Second screenshot" })
  ).toBeVisible();
  await page.keyboard.press("ArrowLeft");
  const image = dialog.getByRole("img", { name: "First screenshot" });
  await expect(image).toBeVisible();
  const beforeZoom = (await image.boundingBox())!;
  const cursor = {
    x: beforeZoom.x + beforeZoom.width * 0.6,
    y: beforeZoom.y + beforeZoom.height * 0.6,
  };
  await page.mouse.move(cursor.x, cursor.y);
  await page.mouse.wheel(0, -200);
  await expect
    .poll(async () => (await image.boundingBox())!.width)
    .toBeGreaterThan(beforeZoom.width);
  const zoomed = (await image.boundingBox())!;
  expect(Math.abs(zoomed.x + zoomed.width * 0.6 - cursor.x)).toBeLessThan(2);
  expect(Math.abs(zoomed.y + zoomed.height * 0.6 - cursor.y)).toBeLessThan(2);

  await page.mouse.down();
  await page.mouse.move(5, 60, { steps: 10 });
  await page.mouse.up();
  await expect(dialog).toBeVisible();
  expect((await image.boundingBox())!.x).toBeLessThan(zoomed.x);

  const reset = dialog.getByRole("button", { name: "Reset zoom" });
  await reset.click();
  await image.dblclick();
  await expect(reset).toHaveText("200%");
  await image.dblclick();
  await expect(reset).toHaveText("100%");

  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(source).toBeFocused();
  await source.press("Enter");
  await expect(dialog).toBeVisible();
  await close.click();
  await expect(dialog).toBeHidden();
});

test("a comment image and its private attachment share the accessible viewer", async ({
  page,
  api,
  apiAs,
  ticket,
}) => {
  const inline = await addImage(api, ticket.name, "purple");
  const agent = await apiAs("agent");
  const comment = await runTicketMethod(agent, ticket.name, "new_comment", {
    content: `<p><img src="${inline.file_url}" alt="Comment screenshot"></p>`,
  });
  const attachment = await addImage(api, ticket.name, "teal");
  await api.update("File", attachment.name, {
    attached_to_doctype: "Comment",
    attached_to_name: comment,
  });
  await openTicket(page, ticket.name);
  const dialog = page.getByRole("dialog", { name: "Image preview" });
  const source = page.getByRole("button", { name: "Comment screenshot" });
  await source.focus();
  await source.press("Enter");
  await expect(
    dialog.getByRole("img", { name: "Comment screenshot" })
  ).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(source).toBeFocused();

  const chip = page.getByRole("button", {
    name: attachment.file_name,
    exact: true,
  });
  await chip.focus();
  await chip.press("Enter");
  await expect(
    dialog.getByRole("img", { name: attachment.file_name })
  ).toBeVisible();
  await expect(dialog.getByRole("link", { name: "Download" })).toHaveAttribute(
    "download",
    attachment.file_name
  );
  await expect(
    dialog.getByRole("link", { name: "Open in new tab" })
  ).toHaveAttribute("href", new URL(attachment.file_url, page.url()).href);
  await page.keyboard.press("Escape");
  await expect(chip).toBeFocused();

  let intercept!: (route: Route) => void;
  const pendingImage = new Promise<Route>((resolve) => {
    intercept = resolve;
  });
  await page.route(`**${attachment.file_url}`, intercept);
  await chip.click();
  await expect(dialog.getByRole("status")).toHaveText("Loading image…");
  await (await pendingImage).abort();
  await expect(dialog.getByRole("status")).toHaveText(
    "Could not load the image"
  );
  await expect(dialog.getByRole("button", { name: "Zoom in" })).toBeDisabled();
});

test("portal screenshots stay in the current tab until the viewer link is used", async ({
  api,
  apiAs,
  pageAs,
  ticket,
}) => {
  const first = await addEmail(api, await apiAs("agent"), ticket.name);
  const customer = await pageAs("customer");
  await customer.addInitScript(() => {
    if (!localStorage.getItem("kb:conversation-layout"))
      localStorage.setItem("kb:conversation-layout", "chat");
  });
  await customer.goto(`/help/tickets/${ticket.name}`);
  const source = customer
    .frameLocator('.portal-thread iframe[srcdoc*="First screenshot"]')
    .getByRole("button", { name: "First screenshot" });
  const dialog = customer.getByRole("dialog", { name: "Image preview" });
  await source.click();
  expect(customer.context().pages()).toHaveLength(1);
  await expect(dialog).toBeHidden();
  await source.dblclick();
  await expect(
    dialog.getByRole("img", { name: "First screenshot" })
  ).toBeVisible();
  const link = dialog.getByRole("link", { name: "Open in new tab" });
  await expect(link).toHaveAttribute(
    "href",
    new URL(first.file_url, customer.url()).href
  );
  await expect(link).toHaveAttribute("target", "_blank");
  const frame = (await dialog.boundingBox())!;
  await customer.mouse.click(frame.x + 5, frame.y + frame.height - 2);
  await expect(dialog).toBeHidden();
  await expect(source).toBeFocused();

  await api.update("User", personas.customer.email, { language: "zh" });
  await customer.evaluate(() =>
    localStorage.setItem("kb:conversation-layout", "timeline")
  );
  await customer.reload();
  await source.dblclick();
  const translatedDialog = customer.getByRole("dialog", { name: "图片预览" });
  await expect(
    translatedDialog.getByRole("button", { name: "放大", exact: true })
  ).toBeEnabled();
});

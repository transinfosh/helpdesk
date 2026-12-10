import { computed, inject, provide, ref, type InjectionKey } from "vue";
import { __ } from "../translation";

export interface PreviewImage {
  src: string;
  alt?: string;
  filename?: string;
}

type Attachment = { file_name: string; file_url?: string | null };
export function isImageAttachment(file: Attachment) {
  return Boolean(
    file.file_url &&
      /\.(?:apng|avif|bmp|gif|ico|jpe?g|png|svg|webp)$/i.test(file.file_name)
  );
}

const ImageLightboxKey: InjectionKey<ReturnType<typeof useImageLightbox>> =
  Symbol("ImageLightbox");

export function provideImageLightbox() {
  const lightbox = useImageLightbox();
  provide(ImageLightboxKey, lightbox);
  return lightbox;
}

export function injectImageLightbox() {
  return inject(ImageLightboxKey)!;
}

export function useImageLightbox() {
  const images = ref<PreviewImage[]>([]);
  const index = ref(0);
  const current = computed(() => images.value[index.value]);
  let trigger: HTMLElement | undefined;

  function open(items: PreviewImage[], position: number, source: HTMLElement) {
    if (!items[position]) return;
    trigger = source;
    source.ownerDocument.getSelection()?.removeAllRanges();
    images.value = items.map((item) => ({ ...item, src: imageUrl(item.src) }));
    index.value = position;
  }

  function close() {
    images.value = [];
  }

  function restoreFocus() {
    if (trigger?.isConnected) trigger.focus({ preventScroll: true });
    trigger = undefined;
  }

  function move(direction: number) {
    const count = images.value.length;
    if (count > 1) index.value = (index.value + direction + count) % count;
  }

  function fromAttachment(
    files: Attachment[],
    file: Attachment,
    event: MouseEvent
  ) {
    const attachments = files.filter(isImageAttachment);
    open(
      attachments.map((item) => ({
        src: item.file_url!,
        alt: item.file_name,
        filename: item.file_name,
      })),
      attachments.indexOf(file),
      event.currentTarget as HTMLElement
    );
  }

  function fromFrameEvent(event: Event) {
    const frame = event.target as HTMLIFrameElement;
    const { images: sources, index: position } = (
      event as CustomEvent<{ images: string[]; index: number }>
    ).detail;
    const elements = frame.contentDocument?.querySelectorAll<HTMLImageElement>(
      ".email-content img[src]"
    );
    const source = elements?.[position] ?? frame;
    open(
      sources.map((src, i) => ({ src, alt: elements?.[i]?.alt })),
      position,
      source
    );
  }

  // A loaded iframe owns its listeners. Mark the body once in case it fires
  // another load for the same document.
  function onFrameworkFrameLoad(event: Event) {
    const frame = event.target as HTMLIFrameElement;
    if (frame.tagName !== "IFRAME" || frame.title !== "Email content") return;
    const content = frame.contentDocument?.querySelector(".email-content");
    if (!content || content.hasAttribute("data-preview-keys")) return;
    content.setAttribute("data-preview-keys", "");
    return bindInlineImages(content, open, false);
  }

  return {
    images,
    index,
    current,
    open,
    close,
    move,
    restoreFocus,
    fromAttachment,
    fromFrameEvent,
    onFrameworkFrameLoad,
  };
}

type OpenPreview = ReturnType<typeof useImageLightbox>["open"];

export function bindInlineImages(
  root: Element,
  open: OpenPreview,
  doubleClick = true,
  selector = "img[src]"
) {
  // An explicitly authored link remains a link. Ordinary inline images get
  // a keyboard trigger as well as the pointer interaction.
  function prepare() {
    for (const image of root.querySelectorAll<HTMLImageElement>(selector)) {
      if (image.closest("a[href]")) continue;
      image.tabIndex = 0;
      image.setAttribute("role", "button");
      image.setAttribute("aria-label", image.alt || __("Image preview"));
    }
  }

  function activate(event: Event) {
    const image = event.target as HTMLImageElement;
    if (!image.matches(selector) || image.closest("a[href]")) return;
    const items = [...root.querySelectorAll<HTMLImageElement>(selector)].filter(
      (candidate) => candidate.getClientRects().length
    );
    const position = items.indexOf(image);
    if (position === -1) return;
    event.preventDefault();
    event.stopPropagation();
    open(
      items.map((item) => ({
        src: item.currentSrc || item.src,
        alt: item.alt,
      })),
      position,
      image
    );
  }

  function onKey(event: Event) {
    const { key } = event as KeyboardEvent;
    if (key === "Enter" || key === " ") activate(event);
  }

  prepare();
  root.addEventListener("keydown", onKey);
  if (doubleClick) root.addEventListener("dblclick", activate);

  // Read-only ProseMirror can replace the image nodes after its parent mounts.
  const observer = new MutationObserver(prepare);
  observer.observe(root, { childList: true, subtree: true });
  return () => {
    observer.disconnect();
    root.removeEventListener("keydown", onKey);
    if (doubleClick) root.removeEventListener("dblclick", activate);
  };
}

function imageUrl(source: string) {
  const link = document.createElement("a");
  link.href = source;
  if (
    link.protocol === "http:" ||
    link.protocol === "https:" ||
    link.protocol === "blob:"
  ) {
    return source ? link.href : "";
  }
  return /^data:image\//i.test(source) ? source : "";
}

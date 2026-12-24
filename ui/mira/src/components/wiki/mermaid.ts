export interface DiagramImage {
  url: string
  width: number
  height: number
}

let count = 0

/** The SVG is shown as an image, so nothing in it can reach the page. */
export async function renderMermaid(
  code: string,
  dark: boolean
): Promise<DiagramImage> {
  const { default: mermaid } = await import("mermaid")
  mermaid.initialize({
    startOnLoad: false,
    securityLevel: "strict",
    suppressErrorRendering: true,
    theme: dark ? "dark" : "neutral",
    // An image cannot load the app font; measure with what it will draw with.
    fontFamily: "system-ui, sans-serif",
    // HTML labels are not valid inside an SVG image.
    htmlLabels: false,
    flowchart: { htmlLabels: false },
  })
  const { svg } = await mermaid.render(`diagram-${++count}`, code)
  const doc = new DOMParser().parseFromString(svg, "image/svg+xml")
  const root = doc.documentElement
  const [, , width, height] = (root.getAttribute("viewBox") ?? "")
    .split(/\s+/)
    .map(Number)
  if (doc.querySelector("parsererror") || !width || !height)
    throw new Error("The diagram is not a valid image")
  root.setAttribute("width", String(width))
  root.setAttribute("height", String(height))
  root.removeAttribute("style")
  const source = new XMLSerializer().serializeToString(root)
  return {
    url: `data:image/svg+xml;charset=utf-8,${encodeURIComponent(source)}`,
    width,
    height,
  }
}

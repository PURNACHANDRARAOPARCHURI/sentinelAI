import { useEffect, useRef } from "react";
import cytoscape, { type ElementDefinition } from "cytoscape";

/** Sender, receiver and their 2-hop neighbourhood. Flagged (blacklisted or mule score >= 0.6) nodes are red. */
export default function NetworkGraph({ elements }: { elements: ElementDefinition[] }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!ref.current) return;
    const css = (v: string) =>
      `hsl(${getComputedStyle(document.documentElement).getPropertyValue(v).trim()})`;
    const cy = cytoscape({
      container: ref.current,
      elements,
      wheelSensitivity: 0.2,
      style: [
        {
          selector: "node",
          style: {
            "background-color": css("--muted-foreground"),
            label: "data(label)",
            color: css("--foreground"),
            "font-size": 9,
            "text-valign": "bottom",
            "text-margin-y": 4,
            width: 18,
            height: 18,
          },
        },
        {
          selector: "node[role = 'sender']",
          style: { "background-color": css("--primary"), width: 28, height: 28 },
        },
        {
          selector: "node[role = 'receiver']",
          style: { "border-width": 3, "border-color": css("--stepup"), width: 28, height: 28 },
        },
        { selector: "node[?flagged]", style: { "background-color": css("--review") } },
        { selector: "node[?blacklisted]", style: { shape: "diamond" } },
        {
          selector: "edge",
          style: {
            width: "mapData(tx_count, 1, 10, 1, 5)",
            "line-color": css("--border"),
            "target-arrow-color": css("--border"),
            "target-arrow-shape": "triangle",
            "curve-style": "bezier",
            "arrow-scale": 0.8,
          },
        },
        {
          selector: "edge[?current]",
          style: { "line-color": css("--stepup"), "target-arrow-color": css("--stepup"), width: 4 },
        },
      ],
      layout: {
        name: "cose",
        animate: false,
        padding: 20,
        nodeRepulsion: () => 9000,
        idealEdgeLength: () => 70,
      },
    });
    return () => cy.destroy();
  }, [elements]);
  return (
    <div>
      <div
        ref={ref}
        data-testid="network-graph"
        className="h-[380px] w-full rounded-md border bg-background"
      />
      <div className="mt-2 flex flex-wrap gap-3 text-xs text-muted-foreground">
        <span>
          <i className="mr-1 inline-block h-2.5 w-2.5 rounded-full bg-primary" />
          sender
        </span>
        <span>
          <i className="mr-1 inline-block h-2.5 w-2.5 rounded-full border-2 border-stepup" />
          receiver
        </span>
        <span>
          <i className="mr-1 inline-block h-2.5 w-2.5 rounded-full bg-review" />
          flagged (mule / blacklisted)
        </span>
        <span>&#9670; blacklisted &middot; orange edge = this payment</span>
      </div>
    </div>
  );
}

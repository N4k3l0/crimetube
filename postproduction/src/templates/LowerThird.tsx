import React from "react";
import { useCurrentFrame, useVideoConfig, spring, interpolate } from "remotion";

interface Props {
  name: string;
  title?: string;
  style?: "modern" | "minimal" | "bold" | "gradient" | "news";
  color?: string;
}

export const LowerThird: React.FC<Props> = ({
  name,
  title,
  style = "news",
  color = "#dc2626",
}) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();

  const slideIn = spring({
    frame,
    fps,
    config: { damping: 15, stiffness: 120 },
  });

  const slideOut = frame < durationInFrames - 20
    ? 0
    : spring({
        frame: frame - (durationInFrames - 20),
        fps,
        config: { damping: 15, stiffness: 120 },
      });

  const translateX = interpolate(slideIn - slideOut, [0, 1], [-400, 0]);
  const opacity = interpolate(slideIn, [0, 0.3, 0.7, 1], [0, 0.3, 0.7, 1]);

  const renderStyle = () => {
    switch (style) {
      case "news":
        return (
          <div
            style={{
              display: "flex",
              alignItems: "stretch",
              transform: `translateX(${translateX}px)`,
              opacity,
            }}
          >
            {/* Red accent bar */}
            <div style={{ width: 6, backgroundColor: color, borderRadius: "3px 0 0 3px" }} />
            {/* Name box */}
            <div
              style={{
                backgroundColor: "rgba(0,0,0,0.85)",
                padding: "12px 24px",
                display: "flex",
                flexDirection: "column",
                justifyContent: "center",
              }}
            >
              <div
                style={{
                  color: "#fff",
                  fontSize: 36,
                  fontFamily: "Inter, Arial, sans-serif",
                  fontWeight: 800,
                  letterSpacing: "1px",
                }}
              >
                {name}
              </div>
              {title && (
                <div
                  style={{
                    color: "#ccc",
                    fontSize: 20,
                    fontFamily: "Inter, Arial, sans-serif",
                    fontWeight: 400,
                    marginTop: 4,
                  }}
                >
                  {title}
                </div>
              )}
            </div>
          </div>
        );

      case "minimal":
        return (
          <div style={{ transform: `translateX(${translateX}px)`, opacity }}>
            <div
              style={{
                color: "#fff",
                fontSize: 32,
                fontFamily: "Inter, Arial, sans-serif",
                fontWeight: 700,
                textShadow: "2px 2px 8px rgba(0,0,0,0.8)",
              }}
            >
              {name}
            </div>
            {title && (
              <div
                style={{
                  color: "#ccc",
                  fontSize: 20,
                  fontFamily: "Inter, Arial, sans-serif",
                  fontWeight: 400,
                  textShadow: "1px 1px 4px rgba(0,0,0,0.8)",
                  marginTop: 4,
                }}
              >
                {title}
              </div>
            )}
          </div>
        );

      default:
        return (
          <div style={{ transform: `translateX(${translateX}px)`, opacity }}>
            <div style={{ color: "#fff", fontSize: 36, fontWeight: 800 }}>{name}</div>
          </div>
        );
    }
  };

  return (
    <div
      style={{
        position: "absolute",
        bottom: 80,
        left: 60,
      }}
    >
      {renderStyle()}
    </div>
  );
};

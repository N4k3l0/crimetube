import React, { useMemo } from "react";
import { useCurrentFrame, useVideoConfig } from "remotion";

/**
 * CaptionRenderer — displays word-by-word animated captions for direct quotes.
 * Only used when the narrator reads someone's exact words.
 * Adapted from HyperEdit's CaptionRenderer.
 *
 * Words array comes from Whisper transcription with start/end timestamps.
 */

interface CaptionWord {
  text: string;
  start: number; // seconds relative to clip start
  end: number;
}

type Animation = "karaoke" | "fade" | "pop" | "bounce" | "typewriter" | "none";
type Position = "top" | "center" | "bottom";

interface CaptionStyle {
  animation: Animation;
  position: Position;
  fontFamily: string;
  fontSize: number;
  fontWeight: "normal" | "bold" | "black";
  color: string;
  highlightColor: string;
  strokeWidth: number;
  strokeColor: string;
  backgroundColor?: string;
  timeOffset: number;
}

interface Props {
  words: CaptionWord[];
  style?: Partial<CaptionStyle>;
}

const DEFAULT_STYLE: CaptionStyle = {
  animation: "karaoke",
  position: "bottom",
  fontFamily: "Inter, Arial, sans-serif",
  fontSize: 48,
  fontWeight: "bold",
  color: "#ffffff",
  highlightColor: "#FFD700",
  strokeWidth: 3,
  strokeColor: "#000000",
  timeOffset: 0,
};

export const CaptionRenderer: React.FC<Props> = ({ words, style: styleProp }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();

  const style = { ...DEFAULT_STYLE, ...styleProp };
  const currentTime = frame / fps;
  const adjustedTime = currentTime - style.timeOffset;

  const { visibleWords, activeWordIndex } = useMemo(() => {
    const visible: { word: CaptionWord; index: number }[] = [];
    let activeIndex = -1;

    words.forEach((word, index) => {
      if (style.animation === "typewriter") {
        if (adjustedTime >= word.start) {
          visible.push({ word, index });
        }
      } else {
        visible.push({ word, index });
      }

      if (adjustedTime >= word.start && adjustedTime < word.end) {
        activeIndex = index;
      }
    });

    return { visibleWords: visible, activeWordIndex: activeIndex };
  }, [words, adjustedTime, style.animation]);

  const positionStyles = useMemo((): React.CSSProperties => {
    const base: React.CSSProperties = {
      position: "absolute",
      left: "50%",
      transform: "translateX(-50%)",
      textAlign: "center",
      width: "90%",
      maxWidth: "90%",
    };

    switch (style.position) {
      case "top":
        return { ...base, top: "8%" };
      case "center":
        return { ...base, top: "50%", transform: "translate(-50%, -50%)" };
      case "bottom":
      default:
        return { ...base, bottom: "8%" };
    }
  }, [style.position]);

  const textStyles = useMemo((): React.CSSProperties => {
    return {
      fontFamily: style.fontFamily,
      fontSize: style.fontSize,
      fontWeight: style.fontWeight === "black" ? 900 : style.fontWeight === "bold" ? 700 : 400,
      color: style.color,
      textShadow: style.strokeWidth
        ? `-${style.strokeWidth}px -${style.strokeWidth}px 0 ${style.strokeColor},
           ${style.strokeWidth}px -${style.strokeWidth}px 0 ${style.strokeColor},
           -${style.strokeWidth}px ${style.strokeWidth}px 0 ${style.strokeColor},
           ${style.strokeWidth}px ${style.strokeWidth}px 0 ${style.strokeColor}`
        : undefined,
      backgroundColor: style.backgroundColor,
      padding: style.backgroundColor ? "4px 12px" : undefined,
      borderRadius: style.backgroundColor ? "4px" : undefined,
      lineHeight: 1.4,
    };
  }, [style]);

  const getWordStyle = (wordIndex: number, word: CaptionWord): React.CSSProperties => {
    const isActive = wordIndex === activeWordIndex;
    const hasStarted = adjustedTime >= word.start;

    switch (style.animation) {
      case "karaoke":
        return {
          color: isActive ? style.highlightColor : style.color,
          transition: "color 0.1s ease",
        };
      case "fade":
        return { opacity: hasStarted ? 1 : 0.3, transition: "opacity 0.3s ease" };
      case "pop":
        return {
          transform: isActive ? "scale(1.2)" : "scale(1)",
          display: "inline-block",
          transition: "transform 0.15s ease",
        };
      case "bounce":
        return {
          transform: isActive ? "translateY(-4px)" : "translateY(0)",
          display: "inline-block",
          transition: "transform 0.15s ease",
        };
      default:
        return {};
    }
  };

  if (visibleWords.length === 0) return null;

  return (
    <div style={{ ...positionStyles, pointerEvents: "none", zIndex: 40 }}>
      <div style={textStyles}>
        {visibleWords.map(({ word, index }, i) => (
          <span key={`${index}-${word.text}`} style={getWordStyle(index, word)}>
            {word.text}
            {i < visibleWords.length - 1 ? " " : ""}
          </span>
        ))}
      </div>
    </div>
  );
};

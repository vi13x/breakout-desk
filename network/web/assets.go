package web

import (
	"embed"
	"io/fs"
)

//go:embed miniapp/*
var assets embed.FS

func MiniAppFS() fs.FS {
	files, err := fs.Sub(assets, "miniapp")
	if err != nil {
		panic("embedded Mini App unavailable")
	}
	return files
}

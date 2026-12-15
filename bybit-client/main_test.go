package main

import (
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"
)

type transport func(*http.Request) (*http.Response, error)

func (fn transport) RoundTrip(r *http.Request) (*http.Response, error) { return fn(r) }

var args = []string{"BTCUSDT", "1700000000000"}

const sample = `{"retCode":0,"result":{"category":"linear","list":[
    {"symbol":"BTCUSDT","fundingRate":"0.0001","fundingRateTimestamp":"1699990000000"},
    {"symbol":"BTCUSDT","fundingRate":"-0.0002","fundingRateTimestamp":"1699961200000"}
]}}`

func stub(t *testing.T, payload string) *http.Client {
	t.Helper()
	c := publicClient()
	c.Transport = transport(func(r *http.Request) (*http.Response, error) {
		if r.Method != "GET" || r.URL.String() != "https://api.bybit.com/v5/market/funding/history?category=linear&endTime=1700000000000&limit=8&symbol=BTCUSDT" {
			t.Fatalf("unexpected request %v %v", r.Method, r.URL)
		}
		for _, name := range []string{"X-BAPI-API-KEY", "X-BAPI-SIGN", "Authorization"} {
			if r.Header.Get(name) != "" {
				t.Fatalf("unexpected header %s", name)
			}
		}
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(payload)), Header: make(http.Header), Request: r}, nil
	})
	return c
}

func TestFundingContract(t *testing.T) {
	c := stub(t, sample)
	if c.Timeout != 6*time.Second || c.CheckRedirect(nil, nil) != http.ErrUseLastResponse {
		t.Fatal("the public client requires a 6 s timeout and no redirects")
	}
	data, err := fetch(args, c)
	if err != nil {
		t.Fatal(err)
	}
	encoded, err := json.Marshal(data)
	if err != nil {
		t.Fatal(err)
	}
	const want = `{"symbol":"BTCUSDT","rates":[{"ts":1699961200000,"rate":-0.0002},{"ts":1699990000000,"rate":0.0001}]}`
	if string(encoded) != want {
		t.Fatalf("invalid snapshot %s", encoded)
	}
}

func TestInvalidData(t *testing.T) {
	for _, payload := range []string{
		`{"retCode":10006}`,
		`{"retCode":0,"result":{"category":"linear","list":[]}}`,
		strings.Replace(sample, "linear", "inverse", 1),
		strings.Replace(sample, "BTCUSDT", "ETHUSDT", 1),
		strings.Replace(sample, "0.0001", "NaN", 1),
		strings.Replace(sample, "1699961200000", "1699990000000", 1),
		strings.Replace(sample, "1699990000000", "1700000000001", 1),
	} {
		if _, err := fetch(args, stub(t, payload)); err == nil {
			t.Errorf("accepted invalid snapshot %s", payload)
		}
	}
}

func TestInvalidArgs(t *testing.T) {
	for _, a := range [][]string{nil, {"BTCUSDT"}, {"BTCUSD", "1700000000000"}, {"BTCUSDT", "x"}, {"BTCUSDT", "0"}} {
		if _, err := fetch(a, stub(t, sample)); err == nil {
			t.Errorf("accepted args %v", a)
		}
	}
}
